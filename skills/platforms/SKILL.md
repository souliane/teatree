---
name: platforms
description: Platform-specific API recipes for GitLab, GitHub, Slack and X (Twitter). Auto-loaded as a dependency by skills that interact with these platforms.
eval_exempt: pure API-recipe reference auto-loaded as a dependency; carries no standalone agent behaviour of its own
compatibility: Linux
metadata:
  version: 0.0.1
---

# Platform References

API recipes for issue trackers, CI systems, and chat platforms. Each platform has its own reference file — load the one matching your project's setup.

## References

| File | Platform |
|---|---|
| [`references/gitlab.md`](references/gitlab.md) | GitLab API, PR validation, pipeline control |
| [`references/github.md`](references/github.md) | GitHub API, pull request workflows, Actions runs |
| [`references/slack.md`](references/slack.md) | Slack messaging, channel discovery |
| [`references/x-twitter.md`](references/x-twitter.md) | X (Twitter) post reading via JSON mirror |

Skills reference these via `See platforms/references/<platform>.md § <section>`.

A repo whose MRs are authored under a non-owner credential gets its MR from `mcp__teatree__pr_create` or `t3 <overlay> pr create <ticket-id>`, never `glab mr create` or `gh pr create`, which write as the owner and leave the MR unapprovable; the recipes stay in `references/gitlab.md` § Create MR and `references/github.md` § Create PR.

A review comment goes out through `mcp__teatree__review_post_comment` (CLI fallback `t3 review post-comment`), which always publishes live and never leaves a draft. On a colleague's merge request under the `afk` or `maintenance` posture it is refused until `t3 review authorize <repo>!<mr> --approver <user-id>` records the owner's authorization, except the factory's own colleague review going on at the merge request's current head, which posts when the preset lets colleague reviews out and otherwise waits with nobody asked; `references/gitlab.md` § Code Review — Posting Comments has the rest.
