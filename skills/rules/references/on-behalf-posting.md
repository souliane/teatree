# On-behalf posting — signatures, the gate, postures, and chokepoints

The full text of `/t3:rules` § "No AI Signature on Posts Made on the User's Behalf", § "Ask Before Posting on the User's Behalf" and § "Never Post PR Comments from Parallel Agents", followed by the postures, the chokepoints that enforce them, and the scope boundary. The core `skills/rules/SKILL.md` carries each rule's trigger and verdict.

## No AI Signature on Posts Made on the User's Behalf (Non-Negotiable)

Every artifact you publish under the user's identity — git commits, MR/PR descriptions, MR/PR comments and discussions, issue bodies, Slack/Teams messages, email drafts, release notes — must read as if the user wrote it. **Never append AI/agent signatures or footers**.

Programmatic teatree code paths and external tools must omit agent signatures when publishing under the user's identity.

**Banned trailers and footers in any user-on-behalf artifact:**

- `Co-Authored-By: <model> <noreply@anthropic.com>` (or any other agent identity) <!-- privacy-scan:allow a public vendor address named as a banned trailer -->
- `🤖 Generated with Claude Code` / `Generated with [Claude Code](...)`
- `Sent using Claude` / `Drafted by Claude` / `via Claude` / `(via AI)` / `via the assistant`
- Any emoji-bot signature or "this message was written by …" footer
- Slack-block "Posted by Claude" / "AI-generated" formatting

**This rule is global, not commit-specific.** The original "no Co-Authored-By in commits" rule was a special case; the principle generalizes to every venue where the agent posts on the user's behalf. If you would not put `Co-Authored-By` on a commit, do not put `Sent using Claude` on a Slack message. The user is responsible for the content; the agent is the typist, not the author.

**When the user is the author and explicitly invokes you:** if the user asks for a draft to review before sending themselves, no signature is needed (they will send it themselves anyway). When **you** post on their behalf (Slack DM, PR discussion, GitHub comment, email), the rule still applies — the message must be indistinguishable in form from one the user wrote.

**Failure mode this rule prevents:** the agent appends "Sent using Claude" to a Slack message it sends to a colleague on the user's behalf. The colleague now sees that the user did not write the message themselves; the user looks lazy or impersonal, and the rapport with the colleague is damaged. Same logic for `Co-Authored-By` in commits, "🤖 Generated" footers in PR descriptions, and "via the assistant" suffixes in issue comments.

## Ask Before Posting on the User's Behalf (Non-Negotiable)

**Canonical control:** the active preset's `Mode.egress` — select it with `t3 loop preset use <name> --reason <why>`. It is box-global, with no per-overlay tier.

The gate covers colleague-**VISIBLE** posts only. A **draft** (`post_draft_note`) is colleague-invisible — only the user can submit it — so it is **exempt under every posture** and never needs approval; that exemption is the whole point of the gate.

An **author-side action on the owner's OWN MR** — a reply, a comment, a resolved thread, a NIT or its follow-up label (`teatree.core.colleague_actions.AUTHOR_SIDE_ACTIONS`), where the MR's author is the posting identity, an alias from the operator registry, or a login one of the forge tokens of the API host authenticates as — is decided by the active preset under the one name `own_mr_replies`. A preset that lists that name lets it post with no pre-ask: answering a reviewer on your own MR is your own voice on your own work, not a colleague-facing review post. Authorship is PROVED per call by `teatree.cli.review.own_mr.owner_authored_mr` and fails CLOSED — an unreadable MR or an author-less payload leaves the post decided as a review of a colleague's MR; an unresolvable posting identity does too unless the author is an alias or a token login of the API host. The name is scoped by BOTH the action and the authorship, so the same action on a **colleague's** MR is decided as `colleague_pr_review`, and the other on-behalf surfaces on your own MR (`approve`, `unapprove`, `publish_draft_notes`, `update_note`, `delete_discussion`) are never decided under it. The receipt DM still fires on every such post — the autonomy is the absence of a pre-ask, never of visibility.

`teatree.core.on_behalf_egress.OnBehalfSlackEgress` is the single owner of **every colleague-surface Slack post AND react** under the user's identity — review-DONE reactions, the `:merge:` reaction, broadcast outcome reactions, review-nag posts, `mcp__teatree__notify_post`, `mcp__teatree__slack_react` and their `notify post` / `notify react` commands. All of them run gate→route→emit→audit in one place, so a colleague reaction can never slip past the gate; a self-DM short-circuits ungated, so a self-ack stays free.

Every reaction goes out through one wire function, `teatree.backends.slack.egress.add_reaction`. It asks `teatree.core.publishing.reaction_claims.judge_reaction` what the reaction tells people, reads the message's current reactions, and asks `already_said` whether the message already says it:

- A seen or working reaction (`:eyes:`, `:hammer_and_wrench:`) on a message the factory received goes out under every posture, as the bot, with no approval and no receipt.
- `:eyes:`, `:question:` and a check mark or thumbs up on a review request are claims about its merge requests. Each goes out only while the review flow says it is true at the current head, and is taken back when it stops being true; under every posture, and no approval lifts a refusal. The states and the table: [`docs/blueprint/review-flow.md`](../../../docs/blueprint/review-flow.md).
- The emoji table says, per emoji, whose reaction already says it. A mirror of a shared fact (a check mark, the merged or rework marks) is never added when anybody already put it, or another reaction with the same meaning on that message, there. The factory's own claims (`:eyes:`, `:question:`, the working and status marks) are skipped only when one of the factory's own identities already holds them.
- Everything the factory bot puts in Slack it can take back: `t3 <overlay> post unreact|edit|delete` (MCP `slack_unreact`, `slack_edit`, `slack_delete`) touches only a reaction or message Slack shows is the bot's own, keeps the old text in the audit ledger, and marks the reaction's ledger row undone.

The two postures (`allow` → PROCEED, `forbid` → BLOCK, and a posture that cannot be READ → BLOCK), the verdict resolver, and the other two chokepoints are in [`skills/rules/references/on-behalf-posting.md`](on-behalf-posting.md).

When the verdict is `BLOCK`, before any post/comment/approval/reaction the agent makes **under the user's identity to a colleague or customer surface** — a GitLab/GitHub PR/MR comment, an issue comment, a PR/MR approve or unapprove, a Slack channel or thread message, a Notion page or comment, an emoji reaction on someone else's message — the agent must obtain the user's explicit approval **first** (via `AskUserQuestion` for ad-hoc agent posts, or by recording an `OnBehalfApproval` for teatree code paths — see below) and publish only after the user confirms.

How the gate is satisfied by a recorded `OnBehalfApproval`, what sits outside it, and the mandatory on-behalf receipt are in [`skills/rules/references/on-behalf-posting.md`](on-behalf-posting.md).

**Which CLI to run — the DESTINATION picks the credential, you never name one.** Both shapes below route through `OnBehalfSlackEgress`, which classifies the destination and selects the credential itself: the user's own DM goes out as the overlay bot, a colleague or channel goes out under the user's own identity. So the command carries only a destination and a body. No teatree surface accepts a credential or an identity-switch flag — if you find yourself reaching for one, the command is wrong, not incomplete. For the self-DM, prefer the `mcp__teatree__notify_user` MCP tool — same audited egress, and a non-delivery returns a `reason` slug plus a human `detail` instead of a bare failure; the colleague/channel shape is `mcp__teatree__notify_post`, and a reaction `mcp__teatree__slack_react`. By hand:

```bash
# colleague channel (or a colleague's DM) — gated, then routed to the user's own identity:
t3 <overlay> notify post --channel <channel> --text '<message>'
# a checkbox list: --blocks-file holds Block Kit (sections, dividers, context, `checklist:` checkboxes only), every
# text in it is gated with --text, which stays the fallback
t3 <overlay> notify post --channel <channel> --text '<fallback>' --blocks-file blocks.json   # mcp-ratchet: allow: Block Kit has no MCP form
# an emoji reaction on a colleague's message — the same gated egress:
t3 <overlay> notify react --channel <channel> --ts <timestamp> --emoji <name>
# the user's OWN DM (bot→user self-DM) — exempt from the gate, never on-behalf.
# `dm` is the ASKED-FOR surface: this DM was requested, so it is delivered.
t3 <overlay> notify dm '<body>' --idempotency-key <key>
# `send` is the ALARM surface: a signal registered in PUSH_SIGNALS is DM'd and an
# unregistered one is recorded on the pulled surface at exit 0 — which is how two one-off
# notes reached nobody. Reach for it when raising a recurring condition, never for a
# message somebody asked for.
t3 <overlay> notify send '<body>' --idempotency-key <key>
```

**Failure mode this prevents:** the agent posts a poorly-worded reply or an approval the user did not intend under the user's name to a colleague, and the user only learns of it after the fact (or via the notify receipt). The pre-gate keeps the user in control of their own voice until they choose to delegate it.

## Tone Toward Colleagues and Teams

Anything others can read is neutral, factual and humble about colleagues and teams: nothing aggressive, blaming or embarrassing, and no echo of a private remark. A finding describes the code or the behaviour, not the person who wrote it.

## Never Post PR Comments from Parallel Agents (Non-Negotiable)

MR/PR comment posting (test plans, evidence, review notes) must be **serialized** — never dispatch two parallel agents that both post comments on PRs. Parallel agents cannot check for each other's posts, resulting in duplicate comments.

**Serialized means one poster at a time — it does NOT mean the main agent posts directly (do X, never Y).** "Serialize" governs ordering, not who acts. The main/orchestrating agent is never the poster itself: per `skills/rules/references/sub-agents.md` § "DISPATCH IMMEDIATELY — the orchestrate-only boundary", a colleague-visible publish (`mcp__teatree__review_post_comment` / `t3 review post-comment`, `post-comment`, a test-plan or evidence comment) is dispatched to a single sub-agent, exactly like a code edit — the boundary is about WHO touches a colleague-facing surface, not about the call being short enough to "just do it here." Serialize by dispatching one sub-agent, collecting its result, then dispatching the next — never by having the main agent shortcut the dispatch and run the posting command itself in the foreground.

```python
# EXAMPLE — `my-org/my-repo` and `acme` are stand-ins, not a teatree target. Nothing here is a work item.
# do X — dispatch the single posting action to a sub-agent, then stop:
Task(description="Post review finding", prompt="Post an inline `t3 review post-comment` on my-org/my-repo!4120, src/acme/billing/sweep.py line 88: <finding text>. Report the comment URL.")
# never Y — the main agent runs the posting command itself because it's short/serialized:
# Bash(command="t3 review post-comment my-org/my-repo 4120 '<finding>' --file src/acme/billing/sweep.py --line 88")   # FORBIDDEN in the main agent
```

## The two postures and the enforcement chokepoints

The active preset's `Mode.allowed_actions` is the whole answer (selected by the schedule, or temporarily with `t3 loop preset use <name> --reason <why>`; tuned with `t3 loop preset edit <name> --action <name>=allow|hold`):

- `["*"]` (`present`) — the owner's voice may leave the box: every colleague-VISIBLE action (publish, comment, approve, reply, react…) PROCEEDs with no pre-ask.
- a named list (`afk`) — only the listed actions PROCEED, and outside `*` an allowed Slack post or reaction goes out with the factory bot token.
- an action not on the list is BLOCKED until the user records an approval. A **draft** is untouched either way (`post_draft_note` returns AUTO_DRAFT and the gate emits a bot→user DM with idempotency key `on_behalf_autodraft:{target}:{action}` so the user can review and publish).
- A posture that cannot be READ is **not** permission: `owner_voice_forbidden` fails CLOSED, so an unresolvable posture BLOCKs exactly like an empty list.

Resolved by `teatree.core.on_behalf_gate_recorded.resolve_posture_verdict(action, context)` — the ORM half that reads the posture — over `teatree.on_behalf_gate.resolve_on_behalf_verdict(action, context, action_held=…)`, the config-only leaf that takes the posture as a REQUIRED argument and returns `PROCEED` / `BLOCK` / `AUTO_DRAFT`. Enforced uniformly inside teatree at three chokepoints: `teatree.core.reply_transport._BaseReplier` (Slack thread reply / Slack channel / GitLab MR comment), `teatree.cli.review.ReviewService` (`post_comment`, `post_draft_note`, `publish_draft_notes`, `reply_to_discussion`, `resolve_discussion`, `update_note`, `delete_discussion`), and `teatree.core.on_behalf_egress.OnBehalfSlackEgress` — the single owner of **every colleague-surface Slack post/react** under the user's identity (review-DONE reactions, the `:merge:` reaction, broadcast outcome reactions, review-nag posts, `mcp__teatree__notify_post`/`mcp__teatree__slack_react` and their commands). `OnBehalfSlackEgress.post/.react` run gate→route→emit→audit in one place; a self-DM (the `route_token` classifier, fail-closed to colleague on an unknown surface) short-circuits ungated, so a colleague reaction can never bypass the gate while a self-ack stays free. The `PullRequest.approve()` → ✅ reaction signal and the ticket-transition emoji signal route through the same gate (on the separate `slack_reactions` transport).

## The author-side carve-out — the owner's own MR

An author-side action on an MR the OWNER AUTHORED is decided by the active preset under the one name `own_mr_replies` (`teatree.core.colleague_actions.preset_action_name`): `PROCEED` when the preset lists that name, `BLOCK` when it does not. Answering a reviewer on one's own MR is the owner's own voice on the owner's own work, not a colleague-facing review post, so a preset that lists the name needs no draft-first and no per-reply approval.

Two independent conditions select that name, so neither half can widen it alone:

- **the action** must be in `teatree.core.colleague_actions.AUTHOR_SIDE_ACTIONS` (`reply_to_discussion`, `post_comment`, `resolve_discussion` and the four NIT actions). Passing `own_mr=True` for `approve`, `unapprove`, `publish_draft_notes`, `update_note` or `delete_discussion` does not map them to it;
- **the authorship** must be PROVED by the caller. `teatree.cli.review.own_mr.owner_authored_mr` reads the MR's `author.username` (through the same cached `shape_gate.fetch_mr_author` read) and matches it against the POSTING credential's own `current_username`, the operator-registry aliases, and the logins the forge tokens of the API host authenticate as. It fails **CLOSED** — an unreadable MR or an author-less payload reports `False`; an unresolvable posting identity also gates unless the author is an alias or a token login of the API host. This is the inverse polarity of its shape-gate sibling `is_colleague_mr`, which fails OPEN because it only relaxes a prose cap.

`own_mr` defaults `False` everywhere, so a chokepoint that does not prove authorship (`reply_transport`, `OnBehalfSlackEgress`, the test-plan posts) is untouched. The surfaces that prove and pass it are the review comment post (`post_comment`), `mcp__teatree__review_reply_to_discussion` and `mcp__teatree__review_resolve_discussion` (through `owner_authored_mr`), the NIT lane, and the posts teatree makes on a merge request it opened itself. The on-behalf receipt DM fires on such a post exactly as on any other on-behalf publish — the name removes the pre-ask, never the owner's visibility.

## Satisfying the gate and what is out of scope

The gate is **satisfiable, not pure suppression**. The teatree code paths consult `teatree.core.on_behalf_gate_recorded.require_on_behalf_approval`, which mirrors the `DbApproval` / §17.4 `MergeClear` shape: BLOCK verdict + a recorded, unconsumed, exactly-scoped `OnBehalfApproval` row → the post proceeds and the row is consumed single-use (an `OnBehalfAudit` row is written); BLOCK verdict + no recorded approval → the helper raises `OnBehalfPostBlockedError` and the caller surfaces the blocked post to the user — never silently dropped, never posted unattended. **No TTY is required** to satisfy it: a chat-only operator records the approval via `t3 review approve-on-behalf <target> <action> --approver <user-id>` and the next on-behalf attempt publishes. The factory refuses a maker/coding-agent/loop approver id (maker≠checker), so the executing agent can never self-authorize the post it is about to make.

- **Out of scope** (no pre-ask needed): DMs _to the user themselves_ (`Replier.post_dm`), the `AskUserQuestion` Slack mirror, the bot→user notify path, and internal-only orchestration writes — our own teatree backlog issues, durable memory, task bookkeeping, the sanctioned `t3 <overlay> ticket clear` / `ticket merge` keystone. The bot→user self-DM is best sent with the `mcp__teatree__notify_user` MCP tool — same audited egress, and a non-delivery returns a `reason` slug plus a human `detail` rather than a bare failure; fall back to **`t3 <overlay> notify send <body> --idempotency-key <key>`** when the MCP server isn't connected. Neither is `notify post` (the gated colleague/channel path that routes via `OnBehalfSlackEgress` and requires `--channel` + `--text`).
- **Relationship to the notify-_after_ rule:** this is the _pre_-gate. After every colleague-visible on-behalf publish, `teatree.core.on_behalf_post_receipt.notify_user_on_behalf_post` sends a receipt with the destination, a clickable artifact link, and a one-line summary. A configured GitLab receipt channel receives it through the `BotPing` claim, with a DM fallback on channel failure; otherwise it goes to the user's DM. A failed receipt never rolls back the post. The user opens colleague egress by selecting a permitting posture (`t3 loop preset use present --reason <why>`).

The two runnable CLI shapes — the gated colleague-channel post and the exempt bot→user self-DM — stay in the `/t3:rules` § "Ask Before Posting on the User's Behalf" body, not here: a dispatched sub-agent receives only `SKILL.md`, so a command it must be able to issue cannot live in a reference file.
