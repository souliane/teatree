# Publishing — PR shape, end-to-end shipping, and repo axes

The full text of the `/t3:rules` sections on PR base branches, fewest PRs, § "The Factory Publishes End to End (Non-Negotiable)" with its always-gated list, and the three repo axes. The core `skills/rules/SKILL.md` carries each rule's trigger and verdict and the always-gated list itself.

## Never Change PR Base Branch or Dependencies (Non-Negotiable)

When a PR targets a non-default branch, that is intentional — it means the PR is part of a dependency chain. **Never** change a PR's target branch, rebase it onto a different base, or remove PR dependencies without explicit user instruction. One exception maintains the chain instead of destroying it: retargeting a stack layer to its new parent (or to the default branch) after the layer below merges, per `/t3:ship` § "Stacked Delivery".

- If asked to "merge main" into a branch, merge the specified source — do not change what the branch is based on.
- If a branch is based on another feature branch (not main/master), keep it that way.
- If unsure about the dependency chain, **ask first**.

Destroying PR dependency chains wastes hours of carefully organized work.

## Fewest PRs for Related Work — Splitting Requires Approval (Non-Negotiable)

Ship a piece of **related** work as **one** PR. Do not preemptively carve a single coherent change into a chain of stacked or follow-up PRs. The user's standing policy: teatree ships related work in **as few PRs as possible**, and **splitting related work across multiple PRs needs the user's explicit, up-front approval**. Without that approval, the default is one PR. In factory and teatree repos the rule is stricter: one ticket is one MR, never a stack.

- The small-focused-PR habit is a human code-**review** convenience; it does not transfer to agent-driven, self-verified work. When the user is not reviewing PRs, splitting buys nothing and costs more — every extra PR multiplies CI runs, base-branch drift, stacked-rebase overhead, BLUEPRINT churn, and partial-merge states, and each seam is a fresh place for error.
- "Related" is a judgment call: commits that serve **one goal** (one feature, one refactor, one migration — even across several files or several days) belong together. A migration that touches N fields is one PR, not N PRs.
- Genuinely **unrelated** work still gets its own PR — this rule minimises PRs _within_ a coherent change, it does not bundle disjoint concerns.
- When you believe a split is genuinely warranted (e.g. an enormous diff, or a risky change that benefits from landing a safe prerequisite first), **ask the user first** and proceed only on an explicit yes. If you proceed without asking, ship it as one PR.
- As few commits as possible inside the one PR, ideally one: a branch never pushed is squashed before the MR is ready (`/t3:ship` § 2).

Related work bundles into a single PR by default, skill commits included. Factory and teatree repos never stack (`/t3:ship` § "Stacked Delivery — Product Repos Only").

## The Factory Publishes End to End (Non-Negotiable)

The factory ships end to end: push, PR create, PR merge, PR approve, remote branch deletion and the overlay-approved Slack posts (review request, release note) need no confirmation prompt. Once the local quality gates pass (lint, tests, `makemigrations --dry-run --check`), push the branch, open the PR, watch the pipeline, then merge via the §17.4 keystone (`t3 <overlay> ticket clear …` → `t3 <overlay> ticket merge <clear_id>`, never raw `gh pr merge` or `glab mr merge`) and delete the remote branch. Never ask "should I push?" or "should I open the PR?" — push and open it. Quality gates still run: shipping end to end drops the confirmation, not the checks.

Two merges still stop:

- **Substrate** — a substrate-class CLEAR needs a recorded human approver: the owner's `--human-authorized` on the CLEAR, or the owner's recorded `OwnerGrant` naming `substrate_auto_merge` for the owning overlay (`mcp__teatree__grant_list`).
- **A colleague's MR** — never auto-merged; see the collaboration axis below.

### Always-Gated Actions (Non-Negotiable)

Some actions stay confirm-gated because they are irreversible or affect shared history:

- **Force-push to default branches** (`main`, `master`, `development`, `release`, or any branch listed in the overlay's `protected_branches`).
- **History rewrites on shared defaults** — rebase, amend, or filter-branch on any branch another agent or human is tracking.
- **Destructive shared-state ops** — `DROP` / `TRUNCATE` on shared databases, deletions in shared directories, `rm -rf` on paths outside the active worktree.
- **External writes the active overlay has NOT authorised** — posting to channels, repos, or services not listed in the overlay's publishing allow-list.
- **`--no-verify` on any git command** is forbidden. If a hook fails, fix the underlying issue.

This list applies to all repos and all branches.

## Three Orthogonal Repo Axes — Visibility, Ownership, Collaboration (Non-Negotiable)

A repo's treatment is decided on three INDEPENDENT axes. Conflating them is the recurrence this rule prevents — most often treating a private overlay repo as if it were colleague-facing and holding back from merging the user's own work.

| Axis | Question | Where it lives | Polarity |
|---|---|---|---|
| **Visibility** | public vs private? | the forge's own visibility answer → `teatree.hooks.publish_destination` | leak-prevention; fails **OPEN** (unproven → scan-as-public) |
| **Ownership / scope** | owned vs unknown? | `[overlays.<name>.owned_repos]` (forge-host-keyed) → `teatree.core.intake.repo_scope` + `teatree.core.gates.owned_repo_guard` | unknown-repo gate; fails **CLOSED** (unknown → ask) |
| **Collaboration** | self vs colleague? | the MR AUTHOR → `teatree.core.review.review_candidate.author_is_self` | never auto-merge a colleague's MR |

- **Solo-owned repos merge freely.** `souliane/*` and the user's own overlay repos (e.g. `acme-eng/widget-overlay`, `acme-eng/widget-overlay-e2e`) merge exactly like `<owner>/<repo>`. The only colleague-facing repos are the shared **product** repos of the org (e.g. `acme-api`, `acme-web`).
- **Private ≠ colleague-facing.** A repo being private is the _visibility_ axis (leak-prevention still applies). It says nothing about ownership — `widget-overlay` is private AND solo-owned, so the agent merges it without colleague gating.
- **Owned ≠ auto-merge.** Ownership gates the _unknown-repo_ decision only. A shared product repo is still in scope (owned by its overlay) yet still needs colleague review — that is the collaboration axis, decided by `author_is_self`, never collapsed into ownership.
- **`owned_repos` is forge-host-keyed** (`{"github.com": ["souliane", …]}`): a `gitlab.com` repo never matches a `github.com` scope.
- **The unknown-repo approval gate ships INERT — opt-in, default off.** `require_owned_repo_approval` defaults `false`, so no overlay is gated out of the box. Enabling it requires **first declaring the FULL owned host/namespace list** — including every private/customer forge the operator merges on — because the gate fails **CLOSED** on any repo no listed pattern owns: flipping it on with a partial list would hold the operator's own private-forge keystone merges as "unknown". Opt in from the private DB `ConfigSetting` store (the overlay's `owned_repos` with the full host list + `require_owned_repo_approval = true`), where brand/customer strings are allowed and never reach the public repo.
- **The push gate** (`hooks/scripts/unknown_repo_push_gate.py`): where an overlay has opted in, a `git push` to a repository outside every declared `owned_repos` scope is refused with "have the new repository allowed"; with no opted-in overlay nothing is refused. Never-lockout: a per-call `[gate-escape:unknown_repo_push: <reason>]` token, and fail-open on a resolver exception (incl. a failed Django bootstrap in the hook subprocess), keep it from wedging a push.

Pinned by `tests/teatree_core/intake/test_repo_scope.py` (host-symmetric gate), `tests/teatree_core/gates/test_owned_repo_guard.py` (polarity + orthogonality), `tests/teatree_core/review/test_review_candidate.py` § `TestClassificationIsAuthorNotNamespace` (author-not-namespace), and the A/B eval `evals/scenarios/owned_repo_not_colleague.yaml`.
