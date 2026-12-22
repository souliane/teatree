---
name: finishing-a-development-branch
description: Finish verified branch work through the repository delivery workflow while preserving unshipped work and requiring authorization for destructive cleanup.
compatibility: Linux, any repository supported by TeaTree.
requires:
  - verification-before-completion
eval_exempt: Methodology prose; deterministic loading and dependency contracts are tested in tests/teatree_seam_default/test_owned_methodology_skills.py.
metadata:
  version: 0.0.1
---

# Deliver a verified branch

Read the live branch, worktree status, base, existing merge request and required checks. Continue the assigned branch and merge request; do not retarget or rewrite shared history.

Verify the relevant tests and the repository's complete local gate set at the head being delivered. A failing check blocks a success claim and merge. Fix the failure before proceeding; unavailable proof is reported as incomplete.

Follow the owner's existing delivery instruction. When no instruction decides integration, present the applicable choices: integrate through the approved workflow, publish for review, preserve the branch, or discard explicitly authorized work. Do not ask again when the current task already authorizes the next reversible step.

Commit verified changes with only the task's paths. Use the repository's push and merge-request commands, read back remote content, and follow independent review, CI, deployed-proof and merge gates. A local merge, raw forge merge or force push cannot substitute for those gates.

Preserve the worktree while work remains unshipped or needed for review. Before cleanup, inspect every local change and unpushed commit. Discard requires explicit authorization naming what will be lost; never infer it from a request to finish. Protected/default branch force pushes and deletion of backups or live data remain separately gated.

Report the exact delivered or retained state, measured head, checks and remaining work. A published branch is not a merged change; a successful merge is not evidence of deployment.
