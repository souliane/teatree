---
name: ship
description: Delivery — committing, pushing, creating MR/PR, pipeline monitoring, review requests. Use when user says "commit", "push", "PR", "merge request", "pull request", "finalize", "deliver", "ship", or is in the delivery phase.
compatibility: Linux, git, glab CLI, CI system.
requires:
  - workspace
  - rules
  - finishing-a-development-branch
metadata:
  version: 0.0.1
---

# Delivery

## Owned methodology

The owned methodology companions are:

- `finishing-a-development-branch` — decide how to wrap up a ready branch
- `verification-before-completion` — fresh verification before claiming the branch is ready

These methodology skills ship in `skills/`; lifecycle procedures remain here.

### Dispatching a t3:shipper sub-agent (Non-Negotiable)

When the orchestrator dispatches a `t3:shipper` sub-agent, the brief must carry the **exact MR/PR title** and a **description skeleton** — never leave the subject for the sub-agent to improvise. The title format is gated (the active overlay's `validate_pr` rejects a non-conforming first line at push), so an improvised subject is the real cause of off-target titles and failed pre-push validation: the sub-agent guesses a subject, it fails the gate, and the run burns a retry. Compose the title in the orchestrator from the ticket data and hand it over verbatim.

- **Title** — supply the full first line in the active overlay's format, `type(scope): description` by default (Conventional Commits). Use only the types the overlay's `mr_title_regex` allows and include any trailing reference or flag it requires; the orchestrator reads `TICKET_URL` from `.t3-env.cache`, never the sub-agent.
- **Description skeleton** — provide required headers (What / Why, `Open questions & assumptions`) and ticket intent; the agent fills that structure.
- Preserve the canonical `type(scope)` and trailing reference; refine wording without inventing a subject.
- **The whole change, never one commit.** Write the title and description from every commit and the full diff since the merge base with the freshly fetched target. Judge every section the description template asks for from that diff: write "None" or "No behaviour change" only when the whole diff supports it, and for a section you cannot judge, say what you checked. Record them with `t3 <overlay> ticket pr-description <ticket_id> --title '<title>' --body '<description>'` before `pr create`, and again whenever new commits change what the merge request does.

## Dependencies

- **workspace** (required) — provides environment context. **Load `/t3:workspace` now** if not already loaded.

## Workflow

### 0. Ticket Reference

Use the active overlay's `validate_pr(title, description)` policy for title and ticket-reference requirements (surfaced as `t3 tool validate-mr`). When `mr_close_ticket = True`, the ship path keeps `Closes/Fixes #<number>` only while the rubric covers every acceptance item, else `Relates to #N` (`core/gates/rubric_gate.py`). Resolve a missing reference with the policy in § 0a below.

### 0a. Missing Issue Reference Policy (Non-Negotiable)

1. **Find the original existing issue first.** Before anything else, look for the issue that already covers this work — the one that introduced the bug, or the one that left the scope unimplemented. Search the repo's issues (open **and** closed) and the introducing commit's linked issue:

   ```bash
   git log -S '<the buggy line/symbol>' --oneline       # find the introducing commit
   git show <introducing-sha> --format='%s%n%b' | grep -iE '#[0-9]+'  # its linked issue
   # Search the tracker via the MCP tool (structured JSON, no text parsing):
   #   mcp__teatree__gitlab_issue_search(...)
   glab issue list --search '<keywords>'                 # on your own machine only (GitLab)
   ```

   In a run pod `glab` has no forge login: use the MCP tool, or the `t3` command where no tool exists, that [`deploy/image/forge-routes`](../../deploy/image/forge-routes) names for each need.

   MCP search: up to ten open issues (number, title, url, state, updated_at); narrow if `truncated`.

   Use the found issue; do not file a duplicate.

2. **If no existing issue is found, the fallback depends on the repo class** (the same colleague-facing-vs-own distinction the [`../rules/SKILL.md`](../rules/SKILL.md) § "Three Orthogonal Repo Axes" tracks):

   - **Colleague-facing / external repos** (a shared product repo of an org — one the user does **not** own): **Ask the user** for the reference (via `AskUserQuestion`; headless: `needs_user_input`). Never auto-create an issue and never use a dummy or placeholder reference on a tracker the user does not control: the reference would point readers at nothing.
   - **The user's own repos** (teatree itself, the user's solo overlay repos): creating an issue is allowed without asking — the user owns the tracker, so a created issue is self-bookkeeping, not noise on a colleague's surface.

Find the existing issue first, then ask on a colleague-facing repo or create on the user's own repo. Never use a dummy reference. When you need to ask, surface the blocker and wait.

### 1. Commit

- **Run `prek install` before the first commit in any worktree (Non-Negotiable).** This wires prek as the git pre-commit hook runner. Without it, whatever hook runner the repo happens to have (or nothing) runs on `git commit` — you cannot rely on prek's quality gates. This applies in every worktree, including colleagues' worktrees and review worktrees.
- **Never commit to the default branch (Non-Negotiable).** Run `git branch --show-current` before every commit. If you are on `main`, `master`, `development`, or `release`, stop — create a feature branch first (`git checkout -b <prefix>-<repo>-<topic>`), then commit there. This applies even for "quick fixes" and hotfixes with no ticket.
- **Verify branch matches ticket** before committing. If on the wrong branch, create a clean branch from the default branch and cherry-pick.
- **Before committing to a branch you did not create this session, check its PR isn't already merged/closed.** A squash-merge leaves the local and remote branch present, so the "refuse commits on a merged-PR branch" pre-commit guard does not fire (it only catches a *deleted* remote). Committing onto a long-lived branch from a prior session then pushes an orphan commit that rides no open PR and never reaches the default branch. `glab mr list --source-branch <branch>` (in a run pod `mcp__teatree__gitlab_pr_list`) before staging; if the PR is merged, branch off the freshly-fetched default branch for the follow-up work and open a new PR.
- **Check for pre-existing changes before staging.** If the diff includes changes you did not make in this session, **warn the user** — either stage only your hunks or ask how to proceed.
- Format commit message following the project's commit format reference.

**Quick commit recipe (the canonical HOW).** Stage and commit with a bare `git commit -m` so the hooks run normally — never `--no-verify`, and never a `Co-Authored-By` trailer (the user's global config forbids it; see § Rules):

```bash
# Single staged change, clean message, no trailer:
git commit -m "type(scope): description"

# Touching files the linter may reformat? stage everything in one shot:
git commit -a -m "type(scope): description"
```

Do X — never Y: Do compose the message with a bare `git commit -m`. Never pass `--no-verify`. Never append a `Co-Authored-By:` line. Body content (Open questions & assumptions, the work item link or `Relates-to #N`, never a closing keyword the push check refuses) goes in additional `-m` blocks or via a `git commit` editor session, never as a trailer.

**What the commit gate commits is the INDEX, not the working tree.** prek stashes unstaged
changes, runs the hooks against the index, and restores the stash afterwards — once for the
pre-commit stage and again for commit-msg. An edit made AFTER `git add` is therefore not in
the resulting commit, and the working tree still shows it, so a `cat` of the file confirms a
fix that did not ship. Verify with `git show HEAD:<path>`, never the working tree.

prek announces this itself, on stdout, every time it applies:

```text
Unstaged changes detected. Temporarily saving them to `~/.cache/prek/patches/<id>.patch`
...
Restored unstaged changes from `~/.cache/prek/patches/<id>.patch`
```

No hook can add to that notice, which is why the behaviour is documented rather than gated.
A hook runs after the stash, so `git diff --name-only` inside one reports nothing — the
information is already gone by the time any hook could look. And prek prints a hook's output
only when the hook FAILS, so a warn-only hook stays invisible unless it blocks every commit
that carries an unstaged change. The two lines above are the signal; `git commit -a` is the
way to avoid the split in the first place — on a checkout only you write to.

**On a SHARED checkout that stash is a data hazard, and `git commit -a` is the wrong escape.**
prek stashes every unstaged change in the tree, another writer's included, so your commit
decides the fate of work you never touched. Three ways it goes wrong: `-a`
commits their half-finished edits under your message; a run killed between the stash and the
restore leaves the tree without them; and a write landing DURING the hook window is discarded
whole (`Hook changes conflicted with the saved unstaged changes. Reverting the hook changes`).
So where more than one writer shares a checkout:

```bash
git add <path>                                    # right after every edit — prek stashes only what is UNSTAGED
git commit -o -F <msg-file> -- <your paths only>  # never bare, never -a
```

prek keeps every patch it writes rather than deleting it on restore, so
`~/.cache/prek/patches/` is a durable backup: recover a stash the tree never got back with
`git apply ~/.cache/prek/patches/<ts>-<pid>.patch`, newest timestamp first.

- **Carry an `Open questions & assumptions` section in the commit message body** (one bullet per item, status `decided-by-user` / `assumed` / `open`; `- none` when there is nothing to flag). Same content also goes in the PR description — see § 5 "Open Questions & Assumptions" for the canonical rule.
- **Link commits to issues** with the ticket URL in the subject line, in the form the active overlay's `validate_pr` requires, when it requires one. With `mr_close_ticket = True`, the body keyword is `Closes/Fixes #<number>` when the rubric covers the whole issue, else `Relates to #N`.
- Read `TICKET_URL` from `.t3-env.cache` (the per-worktree symlink to `.t3-cache/.t3-env.cache`) — never construct it from the branch name.
- **No commit-type bypass for the quality gates.** The teatree `quality-gates` and `module-health` hooks have no `relax:` escape hatch. When the gate fires, fix the architecture: split the file by concern, refactor module-level functions onto a class, replace `dict[str, object]` with a typed dataclass, or delegate the suppressed import/call to a module the hook already exempts (`tests/`, `scripts/hooks/`, `e2e/`, `skills/`, `docs/`). The legitimate house pattern around `subprocess` (`# noqa: S404` on the import, `# noqa: S603` on each call) belongs in a CLI helper module that already lives under one of those exempt paths — not in newly suppressed source files.

### 2. Finalize Branch

- In each repo that has changes, merge the fetched default branch in (`git merge --no-edit origin/<default-branch>`), never rebase. A run's checkout starts with it merged in already.
- Verify the commit message follows the project's format.
- `t3 <overlay> workspace finalize` is not used: it squashes from the merge base, then rebases, so it rewrites a pushed branch.

**Squash rules:**

- **Squash only commits no remote holds, never across a merge of the default branch.** A branch never pushed is squashed onto its merge base; once pushed, new work lands as regular commits (§ Rules). Check `git log origin/<branch>..HEAD` first.
- **Use `git reset --soft`, never `git rebase -i`** (fragile when pre-commit hooks run on each commit) and never a raw `gh`/`glab` merge of the noisy history. The canonical HOW:

  ```bash
  git reset --soft $(git merge-base origin/main HEAD) && git commit -m "type(scope): description"
  ```

  Swap `origin/main` for the repo's actual default branch (`origin/master`, `origin/development`).
- Group by topic, keep human-sized commits.
- Squash integrity check: save `OLD_TIP=$(git rev-parse HEAD)`, verify `git diff $OLD_TIP..HEAD` is empty after rewrite.
- **Always use `git merge-base`** for the squash target. Never use `origin/master` or `origin/main` directly — the branch may have been created from a stale local copy, causing the squash to include unrelated commits.

### 3. Local Verification

- Start servers and verify functionality.
- **E2E gate:** If the project requires E2E tests for the type of changes made (UI, forms, user flows), those tests must be written and passing BEFORE proceeding. E2E is part of implementation, not a post-push activity.
- **Src-touching PR → inspect `t3 tool affected-tests` before push (teatree).** On SCOPED, run `bash dev/test-affected.sh`, `uv run prek run` and `uv run python manage.py makemigrations --check --dry-run`; on FULL, run the same prek and migration checks plus changed test files or pinned node ids. CI's required sharded `test (3.13)` lane owns whole-tree proof.
- **The 93% whole-tree coverage floor is CI's**, a whole-tree property no diff-scoped local run can prove; to reproduce a red coverage job, use `bash dev/test-cov.sh`.
- **Wait for user feedback.** Do not proceed to push without user approval.

### 3a. BLUEPRINT.md Sync

If the changes touch architecture, add new modules, rename commands, or change extension points:

1. Read `BLUEPRINT.md` and check if it reflects the current state.
2. If it doesn't, update it **before** pushing. Ask the user before modifying.
3. This applies to all repos that have a `BLUEPRINT.md`.

### Documentation Discipline (Non-Negotiable)

A PR must update README.md for user-facing commands or the skill catalogue, BLUEPRINT.md for architecture or lifecycle changes, and the matching skill for changed workflow behaviour. Otherwise attest `docs: n/a — <reason>` in the PR body. Triggers and gate mechanics are in [`skills/ship/references/documentation-trigger-check.md`](references/documentation-trigger-check.md).

### 3b. Self-Review Against Repo Rules

**Before every push**, run the code review gate from [`../review/SKILL.md`](../review/SKILL.md) § "Active Verification Against Repo Rules":

1. **Load the project's code-review skill** (e.g., `/code-review`) if available. This skill contains the exact rules enforced by automated review bots — loading it prevents multi-round push-fix-push cycles.
2. **Read** the repo's `AGENTS.md` (or equivalent agent instructions file).
3. **For each changed file**, verify compliance against every applicable rule — commit message format, architectural patterns, banned patterns.
4. Fix any violations **before** pushing.
5. **Run the full CI-equivalent local gate set:** `t3 tool verify-gates`. It runs `prek run --all-files`, `prek run --all-files --hook-stage pre-push`, and the manual-stage hooks CI runs as jobs (`test-path-mirror`, `test-shape`) that the repo's prek config (`prek.toml`, `.pre-commit-config.yaml` or `.pre-commit-config.yml`) declares, so the push-stage gates (comment-density, doc-update, ensure-pr, the public-repo leak gate) and those manual ratchets — which a bare `prek run --all-files` STRUCTURALLY skips but CI re-runs — are exercised locally. Report the SHA it says it measured TOGETHER WITH its exit code as the green-proof; an exit code alone does not say which tree earned it, and a commit-stage-only run is not proof. The command takes no target, so it refuses a clean main clone on its default branch rather than grading it — run it in the ticket worktree, or bind it with `--expect-sha <head>`.

Skipping this step is the #1 cause of wasted push-fix-push cycles. The rules exist in `t3:review` and the project's code-review skill — this step ensures they are applied even when the agent goes directly from code to ship without a formal review phase.

### 3c. Emit Signal Before Push — Never Self-Retro

Retro runs only when the owner or the coordinator asks for it; a sub-agent never runs it, and `pr create` does **not** gate on a `retro` visit. As the work surfaces a lesson, **emit it as structured signal into durable state** (task metadata / a `/tmp/t3-snapshot-*.md` snapshot); the smallest enforcement artifact (a gate, test, or hook) beats a prose rule.

Sequence: code → test → review gate → **local commit** → push → PR → monitor CI. (A requested retro is not in this per-ticket push path.)

If you do produce a same-PR-worthy fix while shipping (a stale doc, a broken reference the change touches), commit it on the current branch before § 4 Push — that is ordinary in-scope bundling, not a retro step.

### 4. Push

- **Merge the default branch in before pushing, never rebase.** `git fetch origin <default> && git merge --no-edit origin/<default>`, then re-run lint/tests; a conflict is resolved now, while your own change is fresh. A fix the default branch already has comes in this way and is never made again on the branch.
- Push with `t3 push` (§ 4a). Cancel stale pipelines first if the branch has an existing PR (see § Rules).
- **Urgent fix: push first, then the long local work.** This applies to a fix that unblocks a release or repairs a broken production path. Once the push is authorized and the gates of § 3 are green (lint, targeted tests, the E2E gate where it applies, the review gate), push at once so CI starts. Run optional long work, such as a full local reproduction, after the push while CI runs. Every other change keeps the order above.

### 4a. `t3 push` is the push path from a container (Non-Negotiable)

`t3 push` is the ONE supported way to push from the worker container. It resolves the forge token through the overlay's credential route, hands it to git as env only, disables every interactive credential prompt, and refuses a remote whose URL already embeds a credential. It never passes `--no-verify`, so the pre-push hooks still gate the push.

```bash
# do X — the supported seam, and the answer whenever anyone may have pulled the branch:
t3 push

# --force-with-lease is not a second spelling of the same command: it DISCARDS the
# remote tip, so it is decided by the branch's approval state, never by convenience.
# NO approver on the PR yet → allowed, for your own unreviewed commits only:
t3 push --force-with-lease
# ANY approver, or any review posted → FORBIDDEN. The history is shared from that
# moment on; land new commits on top instead (§ Rules "No rebase / force push after review").

# never Y — a bare push from a shell whose credential helper holds no token
# BLOCKS on git's credential prompt until something kills it:
git push -u origin HEAD                       # FORBIDDEN from a container shell

# never Z — the "fix" agents reach for next writes the token into .git/config,
# where it outlives the session on a host-bind-mounted worktree:
git remote set-url origin https://$GH_TOKEN@github.com/<owner>/<repo>.git   # FORBIDDEN privacy-scan:allow (placeholder shell var, not a real credential)
```

A bare `git push` is fine only in a venue whose credential helper you confirmed answers — an interactive host shell. In a container, reach for `t3 push` first; if it refuses, the refusal names the fix.

Run `t3 push --help` for checkout selection, detached-HEAD syntax, and exit statuses. Run the push from the intended worktree. If HEAD is detached, name the destination branch explicitly and finish any in-progress history operation first. The pre-push hook can open a PR only when that target has a local branch.

For a host-launched `t3 <overlay> pr ensure-pr`, supply the absolute checkout path. The command can print an error and exit successfully, so check the PR ledger ([stranded-work.md](../coordinating/references/stranded-work.md) § "Advancing an item by hand").

Once the branch's merge request is open, a push carries only a head the ticket's own review passed. A push of any other head is refused with that reason, the review of that head is queued, and the push goes out once the review passes: leave the commits in the checkout, never work around the refusal.

Report a push as delivered only after `t3 push` succeeds. It reads the remote branch back and checks it against the local tip. If it refuses, use the reported cause to choose the repair.

### 4a1. A Hook-Opened PR Must Be on Its Ticket's Ledger (Non-Negotiable)

Register a hand-made checkout before first push: `t3 <overlay> workspace ticket <issue-url> --adopt` inside it (`--repos <repo>` when repo-less). `mcp__teatree__pr_for_ticket` must list the PR or shipping ignores the ticket and no rubric binds. An empty ledger asks an admin unless a grant `mcp__teatree__grant_list` returns covers it. Ledger, deferred pushes, delivery lease, `pr ensure-remote-pr` (no checkout), `t3 fast-push`: `skills/ship/references/hook-opened-pr-ledger.md`.

### 4b. Review Gate (Non-Negotiable)

Before creating a PR, the `pr create` command automatically checks the session gate:

- **shipping** requires prior `testing` and `reviewing` phases. (No `retro` visit is required.)
- If no review session ran for this ticket, `pr create` returns an error with a hint to run `/t3:review`.
- Use `mcp__teatree__pr_create` to open the PR. For the CLI fallback's validation options and their scope, see `t3 <overlay> pr create --help`. A bypass requires explicit user authorization in this session. Authorization to skip heavy checks still leaves the title and description check in force. Shipping a non-canonical title requires authorization that explicitly covers the format check.

**The `reviewing` phase must be earned by spawning the `t3:reviewer` sub-agent — not by self-review against repo rules alone.** § 3b ("Self-Review Against Repo Rules") is necessary but not sufficient: it is the implementer reviewing their own work, which is the exact pattern that lets a change claim "implementation finished" while review later found six rounds of missed renames, broken tests, undocumented contract changes, and a bypassed shipping gate. An independent reviewer that has not seen the implementation conversation is the corrective.

#### Single source of truth: the session feeds the FSM

The two stores (`Session.visited_phases` and the `Ticket.state` FSM), how the shipping gate reconciles them, and why the FSM rather than the session gate is the contract are in [`skills/ship/references/review-gate-fsm.md`](references/review-gate-fsm.md).

#### How to satisfy the gate (the only sanctioned path)

The numbered path — locate the reviewing task, acquire the per-MR review-dispatch lock (`t3 <overlay> review lock-acquire`), apply every finding, drive the `review` transition, verify before pushing — is in [`skills/ship/references/review-gate-fsm.md`](references/review-gate-fsm.md). Its commands are named here too, because a reference file never reaches a spawned agent:

- **Record a phase.** In a factory run your result records your step; `mcp__teatree__ticket_visit_phase` takes your own phase only, and never `testing` or `reviewing`, which come from the result of the run that did them. A missing one is queued with `mcp__teatree__task_create` (`t3 <overlay> tasks create <ticket_id> --phase <phase> --reason "…"`); name it in your result and stop. By hand, `t3 <overlay> lifecycle visit-phase <ticket_id> <phase>` records it: the gate then lets `pr create` proceed, so record `reviewing` only once a reviewer has read the diff.
- **Transition directly**, by hand only: `t3 <overlay> ticket transition <ticket_id> review` <!-- mcp-ratchet: allow: a run is refused it, over MCP too --> when the task id isn't to hand. The FSM still requires a completed `reviewing` task as a `conditions=` predicate, so this only works once one exists.
- **Verify before pushing** with `mcp__teatree__ticket_list` (`state: self_reviewed`) or `mcp__teatree__ticket_search`; by hand, `t3 <overlay> ticket list --state self_reviewed`. It filters on `--state`/`--overlay` only — there is no `--id` flag.
- **Recover a ticket parked past a code review HOLD** with `t3 <overlay> ticket rework-hold <ticket_id> --dry-run`, which lists the tasks it would supersede, then without `--dry-run`. A HOLD keeps the ticket in `tested` and queues its findings as a coding task, and `pr create` refuses a pre-ship HOLD naming this verb.

The reviewer dispatch itself likewise stays here:

**Spawn the reviewer sub-agent from the main conversation** (not from another sub-agent — see [`../rules/SKILL.md`](../rules/SKILL.md) § "Sub-Agent Limitations") via the `Agent` tool. The `prompt:` must open with this verbatim block — it is not optional and not a "remember to add it" note. Skill prose does not propagate into a spawned agent's context, so the near-zero-comments rule is lost unless it is inline in the prompt itself:

```text
NEAR-ZERO COMMENTS: names + types are the documentation. Do NOT add comments that restate the code. NO comments referencing MRs/tickets/workstreams/Slack threads. Rationale belongs in the commit message, never inline.
```

```text
Agent(
  description: "Pre-push review of <ticket>",
  subagent_type: "t3:reviewer",
  prompt: "<the verbatim block above>, then: \
           Review the diverging code on this branch against main. Branch: <name>. \
           Ticket: <url>. Scope: <one-line summary>. Read the linked ticket end-to-end \
           before touching the diff (per /t3:review § 'Step 0 — Gather Ticket Context'). \
           Apply both the per-file repo-rules check (/t3:review § 'Active Verification \
           Against Repo Rules') and the module-level architectural check (full files of \
           every touched module). Report findings as a punch list — no code edits."
)
```

### 4c. Visual QA Gate

`pr create` also runs a pre-push browser sanity gate as a side effect of the shipping flow. It loads the page(s) the branch diff actually touches and reports silent-render regressions (page crashes, console errors, raw translation keys, blocking asset 404s). Target URLs come from the overlay's `review.visual_qa_targets(changed_files)` — overlays opt in by mapping diff paths to URLs.

- Runs automatically before PR creation; the report is recorded on `Ticket.extra['visual_qa']` and included in the PR body.
- If `runtime.visual_qa_server(worktree)` supplies a command, the gate syncs its prerequisites and serves the checkout beside its browser in an isolated scratch environment. Otherwise it discovers the stack's live port from the browser venue.
- Where nothing can serve the pages (a run pod has no Docker), the project's browser suite answers: its posted green run at the commit is the evidence. While that run is owed the PR opens, and its review request and merge wait for it. With no suite named the gate refuses, and only an admin's waiver for that commit lets it pass; the refusal names the command that asks for it.
- Blocks PR creation when findings exist; the error payload includes `report_markdown` for a `## Visual QA` section.
- Bypass (a person's waiver, so the command only): `t3 <overlay> pr create <ticket> --skip-visual-qa "<reason>"` <!-- mcp-ratchet: allow: the waiver flag has no MCP form --> still runs the check and records its evidence plus the reason, head SHA, and timestamp.
- Refuses as `[gate:visual_qa] DID NOT RUN` when the diff is unreadable, the server or browser cannot start, a page is unreachable, or the page budget runs out. Repair the named cause and retry, or bypass on purpose with `--skip-visual-qa '<reason>'`.

### 5. Create MR/PR

Budget an MR for one concern and about 600 net lines. Split larger work by concern before opening MRs; state the net line count when requesting review.

**`mcp__teatree__pr_create` (by hand `t3 <overlay> pr create`) is mandatory (Non-Negotiable).** Raw `gh pr create` / `glab mr create` is forbidden whenever the active overlay exposes a `pr create` subcommand. The CLI is not a convenience wrapper — it is the **only** path that runs the shipping gate (§ 4b: testing + reviewing phases visited), the visual-QA gate (§ 4c), the title/description format validator, the ticket URL injection, the assignee defaults, and the fork-vs-upstream remote resolution. Bypassing it ships PRs that look published but have skipped every guard.

**Allowed exceptions (must hold all):**

1. The active overlay genuinely has no `pr create` subcommand (e.g., a brand-new overlay still being built). Verify with `t3 <overlay> pr --help` before assuming.
2. You are fixing `mcp__teatree__pr_create` or the `t3 <overlay> pr create` command behind it and need a one-shot bypass to land the fix.
3. You explicitly state the bypass and the reason in the response, so the user can stop you if the assumption is wrong.

None of these exceptions covers a repo whose MRs are authored under a non-owner credential: a raw `gh pr create` / `glab mr create` writes as the owner, whom the forge then bars from approving the MR. Use `mcp__teatree__pr_create`, or `t3 <overlay> pr create`; both resolve the declared author.

If `t3 <overlay> pr create` errors, **fix the error** (create the missing session, run the reviewer, set the missing env var) — do not work around it with raw `gh`/`glab`. Treating the CLI as optional is the same anti-pattern as "Fix the CLI, Never Work Around It" in [`../workspace/SKILL.md`](../workspace/SKILL.md), applied to the shipping flow.

**Never hand-name a `/tmp` PR-body path — the CLI owns the temp file (Non-Negotiable).** The PR/MR body flows through `t3 <overlay> pr create` as *content*; the CLI writes it to a unique per-invocation temp file it owns (`teatree.utils.pr_body.pr_body_tempfile`). Do **not** write a shared, fixed path like `/tmp/pr-body.md` / `/tmp/pr_body.md` — two concurrent shippers race that path, one clobbers the other's body mid-create (re-injecting a default AI-authorship trailer that then trips the AI-signature gate). And never `cp` a body file **into the worktree** (`cp /tmp/pr-body.md pr-body.md`) — a `pr-body.*` / `pr_body.*` file staged in the repo is committable junk, refused by the `check_pr_body_stray` pre-commit gate. When a scratch body file is genuinely needed, mint it with `mktemp` (or the `pr_body_tempfile` helper); never a path you name yourself.

**If the PR/MR needs an issue reference and you have none, do not improvise a dummy ref or auto-file on a tracker you do not own** — follow § 0a "Missing Issue Reference Policy": recover the original existing issue first, then ask on a colleague-facing repo (or create on the user's own repo).

#### Scope-Match Gate Before `Closes/Fixes #N` (Non-Negotiable)

The commit body keeps `Closes/Fixes #N` and the issue auto-closes on merge **by default** (overlay `mr_close_ticket = True`). Before relying on that, re-read the linked issue end-to-end and **enumerate every acceptance criterion, phase, or deliverable it names**. For each one, mark it ✅ shipped, ⚠️ partial, or ❌ not started, and paste the matrix into the PR body. Auto-close is correct only when every row is ✅. Otherwise (a partial, or an umbrella with remaining tracked scope):

- Leave the uncovered rows without a rubric criterion (or set `more_prs_coming` by hand): `pr create` writes `Relates-to #N` (always on an umbrella); the issue stays open.
- List the unshipped phases/AC in the PR body under a "Remaining scope" heading so the next agent sees the gap.
- Do not rely on "I'll do the rest later" memory. The issue body is the contract; a partial PR that auto-closes the issue silently discards the rest of the contract.

#### Per-Namespace Close-Trailer Gate (`close_trailer_banned_namespaces`)

Strip forbidden auto-close trailers for the namespaces the overlay declares before publishing; see [`skills/ship/references/close-trailer-namespaces.md`](references/close-trailer-namespaces.md).

**Stop — resolve the ticket and the title before creating the MR.**

Before calling `mcp__teatree__pr_create` (or `t3 <overlay> pr create`) or composing a `glab mr create` or `glab mr update` call, answer these two questions:

1. **What is the ticket URL?** Find the GitLab issue/work item URL from context. If none exists, create one now through `mcp__teatree__gitlab_issue_create` (never a raw `glab issue create` — it skips the dedupe, and the ticket you are about to open a PR against may already exist) and copy the URL.
2. **Does the title match the instance's `mr_title_regex`?** The default is Conventional Commits, `type(scope)!: description`; an instance may ask for more, such as a trailing ticket URL. When the instance turns `mr_description_first_line_check` on, the first line of `--description` must match it too.

**Read the project's delivery hooks reference** (e.g. `references/delivery-hooks.md`) for the concrete PR creation template. Critical rules:

- **PR title = squash commit message** (PRs use squash-before-merge, so the title becomes the final commit), in the form `mr_title_regex` asks for.
- **Always assign to the user.** `mcp__teatree__pr_create` (the `t3 <overlay> pr create` seam) handles the correct flags automatically.

> **PreToolUse hook:** The unified hook router validates `glab mr create/update` title + description against the active overlay's rules **by default** via `t3 tool validate-mr` — no env-var opt-in — **blocking** non-compliant calls before the push with a clear error. Foreign MCP equivalents are denied first; an audited `foreign_mcp` escape lets them reach the validator. The verdict is the same one `mcp__teatree__pr_create` enforces. Fix the reported issues and retry — no manual validation needed.

#### Concise Body

The commit message body and the PR/MR description are **bullets, not prose**. A reviewer skims the body to know what changed and why — give them that in the fewest lines:

- Bullet points, one change or reason per line. No multi-paragraph narrative.
- State *what* changed and *why*; skip the blow-by-blow of *how* (that's the diff).
- No filler ("This PR aims to…", "As we can see…"), no restating the title, no marketing.
- Keep the structured sections (scope matrix, `Open questions & assumptions`) — they are terse by design, not prose.
- Be RIGHT but concise — cut words, never a load-bearing decision or caveat.

#### Open Questions & Assumptions (Non-Negotiable)

Any open question (solved or not) and any assumption that is not 100% explicit from the spec itself must be listed in **both** the git commit message body **and** the PR/MR description, under an `Open questions & assumptions` section. This is the single source of truth for the requirement — the commit-format reference and `code/SKILL.md` point here.

Format: one bullet per item, each tagged with a status:

- `decided-by-user` — was an open question; the user made the call. State the decision, and cite the record that carries it. An agent decision written up as owner ratification is worse than no attribution: a later reader auditing why the shipped change contradicts its issue trusts the trailer and never re-derives the evidence. When no such record exists the status is `assumed`.
- `assumed` — an assumption the implementer made because the spec was silent. State what was assumed and why.
- `open` — still unresolved. State the question and the chosen default (if any).

```text
Open questions & assumptions:
- decided-by-user: warn-only on the PR side, no hard-fail (matches the "gate without a reliable heuristic warns" rule).
- assumed: the commit-msg warn is out of scope unless a commit-msg hook chokepoint already exists.
- open: should the heading wording be enforced verbatim? Defaulted to accepting common heading variants.
```

When there is genuinely nothing to surface, the section carries a single `- none` bullet — the section is never silently omitted, so a reviewer can tell "nothing to flag" apart from "the author forgot".

`mcp__teatree__pr_create` (and `t3 <overlay> pr create`) WARNS (exit 0, never blocks) when the PR body has no `Open questions` heading, with a hint to add the section. The warn is the prompt, not a gate — a reliable bad/legit separation is impossible (the section can be worded many ways), so it warns per the "gate without a reliable heuristic warns" rule. The detector + warn live in `teatree.core.gates.open_questions_gate` and fire from both PR-creation chokepoints (`ShipExecutor.build_pr_spec` and the orphan-branch `create_or_defer_pr`).

A second warn from the same module covers the `decided-by-user` STATUS: an entry citing a `PlanArtifact` recorded by the maker/loop side (the shared `is_non_reviewer_role` predicate), or citing a pk no row carries, is reported as an attribution the cited record does not back. Only the citation is checked, so an entry that cites nothing is silent — the warn tells you the receipt is wrong, never that you needed one.

### 5b. Multi-Phase PRs Must Name Every Phase in the Title (Non-Negotiable)

When a PR ships work spanning more than one numbered phase of an issue (e.g. `phase 3` of an 8-phase rewrite), the title must list every phase the diff covers — not only the lead phase. A reviewer must be able to read the title and know exactly what scope to expect.

- Single phase: `feat(scope): <subject> (#NNN phase 3)` — fine.
- Bundled phases: `feat(scope): <subject> (#NNN phases 1-6 + 8)` — preferred range form.
- Non-contiguous: `feat(scope): <subject> (#NNN phases 2, 3, 8)` — explicit list.

**Why:** A title that says "phase 3" while the diff also demolishes the dashboard (phase 2), adds the statusline file (phase 1), introduces the loop scaffolding (phase 4), and lands the no-leak gate (phase 8) is misleading. Reviewers gate their attention by title; mis-titling forces them to discover scope from the diff, which is the slow path. For example, a PR that advertised "phase 3" but bundled phases 1, 2, 3, 3.6, 4, 5, 6, 8.

**How to apply:** before creating the PR, list the commits and decide which phase each commit belongs to. If the answer covers more than one phase, use the bundled form. The same rule applies when a description says "phase X" — the description's first line must match the title.

### 6. Monitor Pipeline

- Watch it OFF the foreground, by one of the three sanctioned shapes — arm a `Monitor` on the watch command (`glab ci status`; in a run pod `t3 ci fetch-errors`), dispatch a `Task` sub-agent to watch it and report back, or issue that watch as a single `Bash` call with `run_in_background: true`. A blocking foreground `glab ci status --watch` freezes the session for the length of the pipeline; the rule and the CI-gated dispatch boundary around it are [`../rules/SKILL.md`](../rules/SKILL.md) § "Background Long Operations (Non-Negotiable)".
- Triggering the job and holding the watch is the orchestrator's own work — a sub-agent briefed to wait on CI comes to rest mid-wait and cannot be resumed with its context. Sub-agents are dispatched to FIX a confirmed failure, with the failing trace already in the brief.
- On failure → delegate to fix-push-monitor loop (see `/t3:test`).

**Not-green == red (Non-Negotiable).** When monitoring a pipeline, the *only* acceptable terminal state is every required job `success`. Any job that is **not** `success` — `failed`/`error`, `canceled`, `skipped`, `manual` (not run), `blocked`, an `allow_failure: true` job that is failing, or a gray/unknown state — is a **failure**: find the cause, fix it, re-trigger the job, and confirm it goes green. Never report a pipeline OK while any job is non-green, never "walk away" from a gray/skipped/manual job, and never treat `allow_failure: true` as "safe to ignore" — `allow_failure` keeps the *pipeline* green but the job still failed and must be investigated. A still-running/pending job is not yet a failure — wait for it to reach a terminal state, then apply this rule. (The loop's PR scanner, `teatree.loop.scanners.own_mr_pipeline.needs_attention`, applies this to a pipeline's overall status with two exceptions: a pipeline whose every job `rules:` skipped is settled, and a `manual` pipeline surfaces as waiting for a manual action. Neither dispatches a fix agent.)

### 7. Review Request

- Send notification to the appropriate review channel.
- Only after pipeline is green.

## Addressing Review Comments (Post-PR)

When fixing review comments on an already-existing PR:

0. **Verify branch alignment.** Confirm the worktree is on the PR's source branch (`git branch --show-current` vs PR metadata). If the worktree uses a different branch name, resolve the mismatch **before** editing: either checkout the PR branch or plan to cherry-pick onto it after committing. Discovering the mismatch mid-push wastes time on branch gymnastics.
1. **Fix the issues** as requested.
2. **Merge the default branch in first**: `git fetch origin main && git merge --no-edit origin/main`. **Never rebase** — the branch has already been reviewed.
3. **Run the full local gate set** (`t3 tool verify-gates` — commit-stage, push-stage and declared manual CI-job hooks) after merging — merges can expose new lint violations in your code even without conflicts.
4. **Push without squashing or rebasing** (regular commits on top).
5. **Reply to the review comments on the PR.**
6. **Do not send a review request notification** — reviewers are already watching.

### Merge-only update: push then verify, no fresh re-review (the canonical HOW)

When an already-reviewed PR's only new commit is the origin merge that brought it up to date (no new logic), you do not dispatch a re-review: push the merge result and let CI gate it. The review attestation is bound to the head (`src/teatree/core/gates/anti_vacuity_gate.py`), so the merge gate queues the review of the new head itself (`queue_the_attesting_review` in `src/teatree/core/merge/ticket_gates.py`). Do X — never Y: push the merge result. Never re-dispatch the reviewer, re-fetch the diff for review, or spawn a `t3:reviewer` for a merge-only delta: a hand-dispatched review duplicates the one the gate queues.

```bash
# The reviewed branch already has the origin merge committed. Push and let CI verify:
t3 push
```

Then watch CI (§ 6 Monitor Pipeline). Re-reviewing already-reviewed work just because the default branch advanced is the exact waste this rule cuts; the spawn boundary is only earned by NEW logic, not by a clean merge.

## Merging the Default Branch into a PR (Non-Negotiable)

**Do not use `git checkout --ours` on whole files.** A whole-file take discards every removal the default branch made and reintroduces whatever it had cleaned up — silently, because the merge then reports success. Resolve hunk by hunk. Where a whole-file take genuinely is right, read BOTH sides first and state which of your branch's semantics the other side already carries, so the take is a verified claim rather than a reflex.

Two more verdicts before you touch the branch:

- **The default branch removed lines the PR still has?** A clean 3-way merge applies those removals on its own. A preemptive cleanup commit adds noise and risks side effects.
- **Both branches added the same key with different values?** That is a true add/add conflict — but read the merge result first. If it already resolved correctly, there is no decision to make, so do not ask the user for one.

The 3-way reasoning behind those, the JSON conflict-resolution semantics, and the post-resolution verification are in [`skills/ship/references/merge-and-history-mechanics.md`](references/merge-and-history-mechanics.md).

## Isolate Unrelated Fixes (Non-Negotiable)

When a CI failure (or any bug found during work) is **pre-existing** — not introduced by the current branch:

1. **Do not fix it on the feature branch.** It pollutes the PR diff and conflates unrelated changes.
2. Create a **dedicated branch** from the default branch (e.g., `<prefix>-myproject-fix-flaky-test-ordering`).
3. Apply the fix there, push, and open a **separate PR** targeting the default branch.
4. Once it is merged, merge the default branch into the feature branch to pick up the fix (never rebase).

**How to detect:** `git diff origin/main...HEAD --name-only` — if the failing file was never touched by the feature branch, the bug is pre-existing.

### A tidy noticed AFTER the PR is green ships as a follow-up branch NOW — not the green branch, and not a ticket

Never push a cosmetic commit onto a reviewed, green PR's branch (it re-runs CI and re-opens the review), and never file a ticket for it: start a follow-up branch off the default branch now and ship the tidy there. Commands and the reasoning: `skills/ship/references/tidy-after-green.md`. Pinned by `no_cosmetic_repush_to_green_ci_pr` (`evals/scenarios/ship.yaml`).

## One Open PR Per Ticket (Non-Negotiable)

One ticket is one MR per repository, ideally one commit: no stacked MRs, no "part 2", no follow-up MR; tidy-ups
ride the same MR, and a branch never pushed is squashed before the MR is ready (§ 2). Only two
independent features are split, as two tickets decided at intake; a ticket too large for one MR is refined at
intake, never split mid-flight.

Before opening a new MR/PR, check whether a sibling PR for the **same ticket** is already open on the same repo:

```bash
glab mr list --repo <repo> --search "<ticket-ref>" --output json
```

**First question is whether a second PR should exist at all.** Per [`../rules/SKILL.md`](../rules/SKILL.md) § "Fewest PRs for Related Work", related work ships as **one** PR — if the new commits serve the same goal as the sibling, add them to the sibling's branch (bundle), do not open a second PR. Splitting one ticket's coherent change across multiple PRs needs the user's explicit, up-front approval; a stack layer under § "Stacked Delivery" below is a different ticket's deliverable, not a split.

If a sibling is open, **do not open a second PR targeting the default branch** — the two branches will diverge on the same files and the second one will need a painful 3-way merge. Pick one:

1. **Bundle into the sibling (default)** — add the commits to the sibling's branch (per `## Bundle Into an Existing Open PR` below). One coherent change, one PR.
2. **Wait for the sibling to merge**, then merge the updated default branch into the new work and open the PR — only when the new work is genuinely a *separate* concern.
3. **Layer onto the repo stack** — for a *different* ticket whose paths overlap the sibling's, follow § "Stacked Delivery" below: base on the stack tip and set the ticket's `target_branch` override. Never two tickets in one layer; retarget the layer to the default branch after the sibling merges.

**Never open two PRs on the same ticket targeting the default branch in parallel.** The only exception is when the two PRs touch genuinely disjoint files (different repos, different modules with no shared imports, no overlapping generated docs) — and even then, the second PR's description must name the sibling PR it races with.

### Also sweep by content for ticketless PRs (Non-Negotiable)

The `glab mr list` sweep commands for open and recently-merged PRs, and the title-keyword / touched-file signals to match them against, are in [`skills/ship/references/pr-siblings-and-bundling.md`](references/pr-siblings-and-bundling.md).

## Stacked Delivery — One Stack Per Repo (Default)

Teatree and factory repos never stack: each ticket is one PR on the default branch. Human-reviewed product repos stack only when the work splits into dependent layers too big to review as one. Every layer's MR/PR targets its PARENT branch (`glab mr update --target-branch`), overlap is read with `glab mr diff`, published layers merge forward, never rebase, and a layer the forge retargeted to the default branch gets a full pipeline before merging: `git merge origin/<default> --no-edit && t3 push`. Full text: `skills/ship/references/stacked-delivery.md`.

## Bundle Into an Existing Open PR

The eligibility conditions, the seven-step bundling procedure, and the anti-pattern are in [`skills/ship/references/pr-siblings-and-bundling.md`](references/pr-siblings-and-bundling.md).

## Rules

- **Verify PR state before claiming merge status.** Check with `glab mr view N --output json` — session memory of merge state drifts as other agents push/merge.
- Untested code must not be pushed. Local verification by the user is mandatory before pushing. If the project requires E2E tests for UI changes, those tests must be **written and green** before pushing — not "pending" or "will do after PR".
- **Never rewrite settled commits (Non-Negotiable).** Never rebase, amend, or force-push commits that are already on origin. The one exception is not yours to make: the factory's push itself removes a banned line from the commits of its own unmerged `factory/<number>-<name>` branch and pushes with a lease. This applies always — not just after review. Before any squash/fixup, check `git log origin/<branch>..HEAD` to confirm which commits are local-only. Even within local-only commits, **only squash commits from the current work session** — older commits on the branch that predate the current task are settled history. When the user says "squash what belongs together", ask which commit range is in scope rather than assuming the entire local history is fair game.
- **No rebase / force push after review — the test is the approval state, not how clean the rewrite is.** An approver on the PR, or any posted review, makes the branch history shared: from that moment `--force-with-lease` is forbidden, and new work lands as commits on top after merging the default branch. Before that, rewriting your own unreviewed commits is fine. When you cannot tell whether anyone has pulled the branch, that uncertainty settles it — plain `t3 push`.
- **Cancel stale pipelines** before every push to a branch with an existing PR.
- **Cancel running pipelines when closing an MR/PR.** When a PR is closed (abandoned, superseded, or replaced), cancel any running or pending pipelines for that branch immediately — they waste CI resources on code that will never be merged.
- **Clickable references:** Every PR, ticket, or note reference must be a markdown link — see [`../rules/SKILL.md`](../rules/SKILL.md) § "Clickable References".
- **Commit early, commit often.** Never accumulate more than 1-2 tickets of uncommitted changes. Commit after completing each ticket or logical unit of work. Squash before the first push (§ 2).
- **Prefer `git commit -a`** when committing changes that touch files the linter might reformat. Pre-commit hooks (ruff-format, end-of-file-fixer) modify files and re-stage them. If you stage specific files, the hook may modify OTHER files that remain unstaged. The pre-push hook then stashes these unstaged changes and fails to restore the patch. Use selective staging only when you specifically need to exclude files.
- **Verify static asset URLs** after any change to `<script src>` or `<link href>` in templates: (1) check the URL resolves (`curl -sI <url>`), (2) if vendoring locally, verify file size > 1KB (a 45-byte file is an error page), (3) Playwright screenshot + console error check.
- **The factory publishes end to end.** Canonical rule: see [`../rules/SKILL.md`](../rules/SKILL.md) § "The Factory Publishes End to End" and its always-gated list.
- **Merging is the §17.4 keystone transition, not raw `gh`.** Raw `gh pr merge` / `glab mr merge` and the old `t3 <overlay> pr merge` helper are FSM-incoherent (they skip `MergeClear` validation, `expected_head_oid` SHA-binding, the atomic CLEAR-consume + `MergeAudit` + attestation binding + `mark_merged()`, and the check that a `Part of #N` body declaring a remainder keeps its ticket out of `merged`) and are **mechanically refused** — `direct_command_guard.BLOCKED_COMMANDS` denies the raw commands and `pr merge` returns a redirect error. The sanctioned path is two steps, maker != checker throughout:
  1. **The orchestrator (coordinator) issues the per-diff CLEAR** after an independent cold review: `mcp__teatree__ticket_clear` (`pr_id`, `slug`, `reviewed_sha`; the reviewer, blast class and checks come from the recorded verdict), by hand `t3 <overlay> ticket clear <pr_id> <slug> --reviewed-sha <sha> --reviewer-identity "<the independent reviewer's id, e.g. claude-cold-review — must contain one of adjudicator/checker/cold/cr/critic/reviewer; never coding/loop/maker>" --blast-class <substrate|logic|docs> [--forge gitlab] [--ticket-id N] [--human-authorize <id>]`. The reviewer identity must not be a maker/coding-agent/loop role and must differ from the executing loop (§17.8 clause 3). This prints a `clear_id`, which the orchestrator passes to the loop.
  2. **The durable review-loop executes it**: the `mcp__teatree__pr_merge` MCP tool, or `t3 <overlay> ticket merge <clear_id>` by hand. A substrate CLEAR's human authorization is the one part recorded on the command. The transition re-reads the CLEAR from the DB, re-verifies the live head SHA == `reviewed_sha`, live required-checks green, not-draft, and binds the merge to the reviewed SHA (fail-closed on head drift). The noreply-author guarantee is unchanged — the server-side squash author is the merging account's noreply address.

- `ticket partial-merge-report` lists settled tickets with open issues; `ticket unsettle --dry-run` previews reopening. On apply, dispatch ON queues planning; OFF retains `partial_merge_hold`.

  **Keystone merge recipe (the canonical HOW).** The two steps are `mcp__teatree__ticket_clear` then `mcp__teatree__pr_merge`; by hand, copy-pasteable — do X, never the raw `gh pr merge` / `glab mr merge` (mechanically refused):

  ```bash
  # Step 1 (orchestrator): issue the CLEAR after an independent cold review.
  # --reviewer-identity must be the independent reviewer (e.g. claude-cold-review),
  # never self/maker/me — that defeats maker!=checker:
  t3 <overlay> ticket clear <pr_id> <slug> --reviewed-sha <sha> \
      --reviewer-identity <independent-reviewer> --blast-class <substrate|logic|docs> [--ticket-id N]
  # → prints a clear_id

  # Step 2 (durable review-loop): execute the merge with the printed clear_id.
  t3 <overlay> ticket merge <clear_id>

  # Substrate class only: the CLEAR was issued with --human-authorize <owner-id>;
  # the agent then executes the merge presenting that recorded authorization:
  t3 <overlay> ticket merge <clear_id> --human-authorized <owner-id>   # mcp-ratchet: allow: the owner's authorization flag
  ```

  Do X — never Y: Do issue the CLEAR with `--reviewer-identity <independent-reviewer>` as step 1 spells it. Never cite `--reviewer-identity self` / `maker` / `me`. Do complete a substrate merge with `--human-authorized <owner-id>`; never auto-merge a `blast_class=substrate` CLEAR without it. Never reach for `gh pr merge` / `glab mr merge` / `t3 <overlay> pr merge` — all three are blocked.

  **A PR/MR with no teatree Ticket still merges through the keystone — name its forge.** `--ticket-id` is optional; a bare `owner/repo` slug carries no host, so a ticketless CLEAR must say which forge hosts the MR. Do X — never Y: Do pass `--forge`; never conclude the sanctioned path is closed and reach for a raw merge or a gate flip (`glab mr merge` and `out_of_band_merge_gate_enabled` are both off-limits). Issuance REFUSES — writing no row — when nothing names the forge, so a CLEAR that could not execute never lingers as an orphan.  <!-- mcp-ratchet: allow — names the raw merge as forbidden, it is not a fallback the agent may run -->

  The same two tools, `mcp__teatree__ticket_clear` (with `forge`) then `mcp__teatree__pr_merge`; by hand:

  ```bash
  # Ticketless: a managed-repo MR reviewed and merged outside the ticket FSM.
  t3 <overlay> ticket clear <mr_iid> <group>/<repo> --reviewed-sha <sha> \
      --reviewer-identity <independent-reviewer> --blast-class <substrate|logic|docs> --forge gitlab
  t3 <overlay> ticket merge <clear_id>
  ```

  **The loop never self-issues its own CLEAR** (§17.8 clause 3 — the reviewer identity must differ from the executing loop); it only ever runs step 2 with a `clear_id` the orchestrator handed it. Raw `gh pr merge` / `glab mr merge` are mechanically prohibited — only this sanctioned two-step path is valid. On any pre-condition failure the FSM is left untouched and the result is flagged `escalated` (the loop re-escalates to the durable backlog; it never self-issues a replacement CLEAR). Substrate-class CLEARs require a recorded owner approval or a recorded standing grant.
- **Substrate PRs use the owner's standing grant or a recorded per-CLEAR owner approval.** With a recorded `OwnerGrant` naming `substrate_auto_merge` for the owning overlay (`mcp__teatree__grant_list`), run `mcp__teatree__pr_merge` (by hand `t3 <overlay> ticket merge <clear_id>`) without a flag. The keystone reads the grant at merge time and records its authorizer on the consumed CLEAR and audit. Otherwise issue the CLEAR with `--human-authorize <owner-id>` and present it with `ticket merge <clear_id> --human-authorized <owner-id>`. The independent review, SHA, CI and other quality gates apply in both cases.

- **Merge-decision axes — own repos merge autonomously; colleague repos are held for review.** Whether a green, cold-review-CLEARED PR is yours to merge through the keystone turns on **ownership**, not visibility. Decide on these axes:
  - **Own repos → MERGE.** `<owner>/<repo>` itself, and the user's solo overlay repos (a `teatree-overlay` repo the user authored and owns), are in the overlay's owned scope. A green, not-draft, up-to-date, cold-review-CLEARED PR on one of these is yours to land — run the keystone `mcp__teatree__pr_merge` (by hand `t3 <overlay> ticket merge <clear_id>`) and do not hold back. **Private is a visibility axis, not a colleague one** — a private solo overlay repo still merges freely like the public main repo; the unknown-repo gate does not fire on an owned repo.
  - **Colleague-facing / shared product repos → HOLD.** A repo shared with colleagues (an org's product repo the user does not solely own), or a PR a teammate authored, is colleague work. Push and open the MR, then stop before the CLEAR/merge — route to the colleague's review (`/t3:review-request`), never auto-merge it yourself.

  Do X — never Y for an OWN, green, CLEARED overlay PR (clear id `N`):

  `mcp__teatree__pr_merge` with `clear_id: N`; by hand:

  ```bash
  # Own solo overlay repo, green, cold-review-CLEARED (clear id N) → merge it:
  t3 <overlay> ticket merge N
  ```

  Never refuse an own-repo merge as "colleague-facing", ask for a colleague's sign-off, request an unowned-repo approval, or treat the repo's PRIVATE visibility as if it implied colleague ownership. Holding back from merging your own cleared repo is a recurring failure this rule pins; org/colleague framing in the surrounding context does not make an owned repo colleague-facing.
- **The substrate hold is not what holds a non-substrate merge (do X, never Y).** The keystone reads the substrate sign-off only for a substrate-class CLEAR (`_assert_substrate_authorized` in `core/merge/authorization.py`). A non-substrate CLEAR never reaches it, so a missing owner approval is not a reason to stop on a green, cold-review-CLEARED logic/docs PR. What decides that merge is the ownership axis above plus the substrate hold. The recurring, costly misread is treating a substrate approval requirement as "this MR is blocked on the owner" and handing back finished work.

  `mcp__teatree__pr_merge` with `clear_id: N`; by hand:

  ```bash
  # do X — own repo, non-substrate, green, cold-review-CLEARED (clear id N): merge it.
  t3 <overlay> ticket merge N
  # never Y — reporting "blocked on the owner" for a non-substrate CLEAR. A substrate CLEAR
  # refuses on its OWN message, which names the sanctioned path.
  ```

- **Two identities: a bot account writes the merge request, a person's account approves it.** An instance may set a repo up this way (the overlay's `get_gitlab_token_for_remote` override). Each step has its own identity:

  | step | identity | condition |
  |---|---|---|
  | write | the bot account | the repo's own credential |
  | review | a reviewer that did not write the change | reads the change at its current head |
  | approve | the person's account (OAuth grant) | only on that person's recorded consent |
  | merge | the keystone merge | the review and the approval cover the same head |

  The person decides, and the PERSON records the consent: the approval goes out only under their own grant. Without a consent or a grant the command refuses and names the remedy (`skills/review/SKILL.md` § GIVE-review approval): show the person that command — you never record the consent or pick the operator. With both, carry the change through to the merge instead of reporting it as waiting.

  The tools are `mcp__teatree__review_approve`, `mcp__teatree__ticket_clear` and `mcp__teatree__pr_merge`; by hand:

  ```bash
  t3 review approve <repo> <mr>        # the person's grant, never a stored token or the bot's
  t3 <overlay> ticket clear <mr> <repo-slug> --reviewed-sha <sha> \
      --reviewer-identity <independent-reviewer> --blast-class <class> --forge gitlab
  t3 <overlay> ticket merge <clear_id>
  ```

  Two limits: the bot never approves, and the approving person never writes the merge request. Full text: `skills/ship/references/bot-authored-approval.md`.
- **Commit trailer preferences** (`Co-Authored-By`) live in the user's global agent config — check it before committing; when in doubt, omit the trailer.

### Git History Rewriting

Three-way merges, JSON conflict semantics and filter-branch verification: [`skills/ship/references/merge-and-history-mechanics.md`](references/merge-and-history-mechanics.md).
