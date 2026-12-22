# Filing and leaks — visibility, triage, observed facts, silent scrubs

The full text of the `/t3:rules` sections on publishing to external repos: visibility checks, `needs-triage`, observed versus inferred, § "Leak Remediation — Silent Scrubs", followed by the word list, the per-artifact required form, and the grep that checks it. The core `skills/rules/SKILL.md` carries each rule's trigger and verdict.

## Verify Repo Visibility Before Filing External Issues (Non-Negotiable)

Before creating an issue, PR, discussion, or any body of content on an external repo, **check the target repo's visibility**:

```bash
gh repo view <owner>/<repo> --json visibility,isPrivate
```

If the target is **PUBLIC**, the body must not contain internal identifiers: customer names, internal GitLab/Jira/Notion URLs, client-specific repo names, ticket IDs from private trackers, CI job/pipeline IDs, local filesystem paths (`/Users/…`, `/home/…`), environment variable values, or internal hostnames. Replace with generic placeholders (`<repo>`, `<namespace>`, `<ticket_url>`, `<worktree_root>/<ticket>/<repo>`) before posting.

**Every public artifact, not only a filing.** The check covers an issue, a PR body, a comment and a commit message alike: before any of them lands on a public repo, ask what the text discloses about something that is not public. Two classes are easy to miss because they carry no identifier a term list would catch.

**A credential's posture.** Never publish:

- the credential's name, or the store or path holding it;
- its reach — a repo count, "all repositories", or which repos it can touch;
- the permissions it holds or lacks;
- whether or when it expires;
- where to view or change it.

Quoting what the public repo already says adds nothing: a checked-in script path, a documented required scope, a public CI log line. Publishing what a live probe measured is the disclosure. An operational ask ("rotate the secret; the nightly job fails on it") is fine; a description of what the credential can do is not.

**Another repo's non-public state.** Never publish:

- a private repo's name;
- its PR or issue numbers and their states — which are green, which have stalled;
- its file paths, a failing test's path included, or its internal ticket ids;
- its backlog health — how much is open, how long its work has stalled.

Scrubbing the name alone is not enough: an unnamed repo's stall duration, PR count or failing test's path is still its state. State the impact generically ("a PR can stay stalled indefinitely"), never as what that repo measured. File such a finding in that repo's own tracker, or give it to the owner in session. When the fix lives in the public repo, describe the defect in the public repo's own code, without naming or quoting the private one.

Detail a finding genuinely needs stays out of the artifact and goes to the owner in session. No gate matches a word list, and none can see a synthesis such as a credential's measured reach: this judgement is the agent's.

**Ambiguous destinations need a question.** When the user says "file a bug" without a repo and there are multiple candidates (public upstream vs. private overlay, team repo vs. personal repo), use `AskUserQuestion` to confirm the target before writing the body. Never guess — the cost of asking is low; the cost of publishing internal info is high.

**The authorization to "file a bug" does not authorize posting internal info to a public repo.** User instructions like "file a teatree bug" authorize the _action_ of filing, not the _destination_. A public target always requires a scrubbed body.

## Self-Apply `needs-triage` on Agent-Filed Issues (Non-Negotiable)

`needs-triage` is a maintainer-review gate: the autonomous loop's issue-implementer claim path filters out any open issue carrying it (`decide_intake` in `core/intake/factory_admission.py` returns `IGNORE_NEEDS_TRIAGE` before the claim), so the factory never starts an issue the maintainer has not cleared.

The complication is that the factory files its own backlog issues **as the maintainer's own account** (e.g. `souliane`). The auto-apply GitHub Action keys on the issue author, so it cannot distinguish a human maintainer's issue from an agent-filed one — both look like the maintainer. The author-only Action therefore can't gate agent-filed issues on its own.

The convention closes that gap: **an agent self-applies `needs-triage` by default on anything it files that is not a direct user implementation order.** Concretely:

- When the agent files an issue autonomously (a backlog item surfaced mid-session, a research finding), include `needs-triage` in the labels.
- Omit `needs-triage` only when the user explicitly directed the implementation (the issue is the tracking record for work the user asked for now).
- Teatree's programmatic filing path encodes this: `src/teatree/core/answering/work_item_filing.py` adds `NEEDS_TRIAGE_LABEL` to every issue that is not in an admin's own words.

When in doubt, apply `needs-triage` — a withheld issue costs the maintainer one label-removal; an un-withheld one risks the factory implementing something the maintainer never decided to build.

The label governs an issue that is going to exist. Whether it should exist at all is decided one step earlier by the backlog-reuse precondition — search the open backlog, extend a suitable host rather than adding a near-duplicate, one issue per root cause — which is canonical in `AGENTS.md` § "Issue Creation" and is not restated here.

## A Filed Issue Separates OBSERVED From INFERRED (Non-Negotiable)

A root-cause claim in a filed issue is load-bearing: the next reader starts from it, so a wrong mechanism sends them down the wrong path and costs more than filing no mechanism at all. Keep the two apart in the body, labelled:

- **Observed** — the commands run, their verbatim output, the states read, the `file:line` inspected. Reproducible: anyone re-running it gets the same thing.
- **Inferred** — the mechanism you believe connects those observations. A hypothesis until an experiment separates it from the alternatives.

Then:

- **An inference written in the observed voice is a claim you did not make.** "X fails because Y", when all you saw was X, reads to the next person as a measured fact.
- **When the mechanism rests on a SINGLE observation, say so and name the experiment that would confirm it.** One observation is consistent with several mechanisms; naming the discriminating experiment turns a guess into a next step.
- Stated uncertainty is cheap; a confidently wrong root cause is not — and it is invisible, because a plausible mechanism is never questioned again.

This is the published-artifact sibling of § "Re-Validate a Reused Guard in a New Destructive Context" and its "mark every load-bearing premise VERIFIED or UNVERIFIED" clause: that rule scopes to a sub-agent BRIEF, this one to anything that leaves the machine.

## A Ticket Description Is One Current Text

A requirement added to a ticket rewrites the whole description as one current-state text. The forge keeps the old versions. For a scoped revision, pass the complete revised `##` section with its existing title to `ticket comment --purpose`. For a change spanning prose or renamed sections, read the current body, revise it as a whole, and send the complete draft through `publish issue-body`. Preserve the other requirements.

A bug found while working is fixed at once, without a ticket, and ticketless merges are normal. Only a complicated, non-blocking, long bug takes the ticket path, after the owner is asked.

Before filing anything, search for a related ticket and extend it. The filing path already refuses a candidate set nobody judged.

## Security Wording Stays Off Every Repository Surface

A security issue — a leaked credential, a vulnerability, an access incident, or a statement that one happened — never goes on a repository surface: a commit message, a branch name, an MR or PR title or description, an issue, a review note, a code comment, a doc, a test name. Private repositories are included. The owner is asked first, and a brief for another agent carries this limit without restating the fact.

## Leak Remediation — Silent Scrubs (Non-Negotiable)

When remediating a privacy leak on a public repo (force-push to drop PII, delete a comment that exposed a credential, rewrite a branch that leaked internal data), **every public artifact produced during the remediation must be neutral**. Do not name what leaked, do not name that a leak occurred, do not describe the scrub. Announcing the remediation on a public surface amplifies the leak (Streisand effect) — the commit subject, the PR comment, and the branch name are all crawled, cached, and indexed.

## Banned words, required form, and the pre-done grep

**Banned words in any public artifact produced during remediation** (commit subject/body, PR or issue description or comment, release note, changelog, public branch name):

`leak` / `leaked` / `scrub` / `redact` / `real` (as in "real phone number") / `private` / `personal` / `sensitive` / `accidental` / `accident` / specific classes of the leaked data (`phone`, `email`, `password`, `token`, `credential`, `secret`, `key`, `address`, `ssn`).

**Required form:**

- **Scrub commit subject:** neutral verb only. Good: `fix(<scope>): update example values`, `refactor(<scope>): replace placeholder`, `docs(<scope>): refresh example`. Bad: `scrub real phone number`, `remove leaked credential`, `redact personal email`.
- **Remediation branch name:** no signal. Good: `fix/update-examples`, `chore/refresh-docs`. Bad: `fix/scrub-phone-leak`, `hotfix/leaked-token`.
- **Closing a remediation PR:** prefer no comment at all. If one is required, keep it to the shortest neutral phrasing (`Superseded.` / `Not needed.`). Do not explain _why_.
- **Public push description:** same rule. No class-of-data words.
- **Secure explanations** (to GitHub Support, to the user, to incident response) belong only in the corresponding private channel — never in git history or public comments.

**Pre-done grep** (run before claiming the remediation is complete):

```bash
git log --format='%H %s%n%b' <branch-start>..HEAD | \
  grep -iE 'leak|scrub|redact|real|private|personal|sensitive|accident|phone|email|password|token|credential|secret|address'
```

Also grep every PR/issue body or comment authored during remediation. Any hit is Streisand — rewrite the artifact (or delete the comment) before declaring done.

**Why:** A commit subject is as public as the diff, and a PR-close comment is permanent. Describing what was removed tells the next reader exactly what used to be there and where to look in the commit graph. The fix is silent.

## Privacy Scan Before a Push

Scan every branch commit's own patch, not the net diff: a value one commit adds and a later commit removes is absent from the net diff yet still published.

```bash
git -C "$FACTORY_SRC_DIR" log --patch --format= @{upstream}..HEAD | t3 tool privacy-scan -
git -C "$FACTORY_SRC_DIR" log --format='%H %s%n%b' @{upstream}..HEAD | t3 tool privacy-scan -
```

The second scan covers commit subjects and bodies, which are as public as the diff. Also grep every PR, issue and comment body you authored this session and the branch name. The scan exits 3 on any finding (1 is a crash, 2 a usage error), and the owner resolves it before the push.
