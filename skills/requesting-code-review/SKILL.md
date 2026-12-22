---
name: requesting-code-review
description: Prepare an independent review of an implemented change with exact base and head, requirements, verification evidence, and unresolved risks.
compatibility: Linux, any repository supported by TeaTree.
requires:
  - verification-before-completion
eval_exempt: Methodology prose; deterministic loading and dependency contracts are tested in tests/teatree_seam_default/test_owned_methodology_skills.py.
metadata:
  version: 0.0.1
---

# Request an independent review

Use the repository's review workflow after a substantial implementation unit, before integration, or when a fresh diagnosis would help. Never omit a required review because the diff is small.

Prepare a factual packet for a cold reviewer:

- Requirement and acceptance criteria, planned test strategy, and behaviors preserved by a replacement.
- Repository, existing target branch, base SHA, review head SHA and complete diff scope.
- Changed entry points and consumers, tests run with their results and measured heads, and honest verification limits.
- Open questions, assumptions and risks that require particular attention.

Dispatch an independent reviewer through the supported review seam. Supply facts and artifact locations, not a desired verdict. The reviewer must inspect the implementation and tests, including missing behavior, vacuity, duplication and compatibility.

Evaluate all findings under `t3:receiving-code-review`. Fix blocking findings, verify the changes, and request review of the new head; an earlier head's approval cannot cover later edits without the required delta review. A missing or unreadable review is incomplete evidence, never approval.

Publish requests and review comments only through the authorized repository workflow. Keep self-review distinct from independent approval, and preserve the current base and dependencies.
