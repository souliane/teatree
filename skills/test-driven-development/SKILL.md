---
name: test-driven-development
description: Implement or fix observable behavior with a regression observed failing before the change and passing afterward.
compatibility: Linux, any repository supported by TeaTree.
requires:
  - verification-before-completion
eval_exempt: Methodology prose; deterministic loading and dependency contracts are tested in tests/teatree_seam_default/test_owned_methodology_skills.py.
metadata:
  version: 0.0.1
---

# Build from an observable failure

Before production edits, choose the public entry point and the behavior a defect would violate. Write the smallest test that distinguishes correct behavior from that defect; mock only external boundaries you cannot control.

1. Run the test on the unchanged implementation. Confirm it fails because the behavior is missing or wrong. An import error, bad command, or unrelated fixture failure is not the required RED.
2. Implement the smallest change that satisfies the behavior. Preserve existing contracts and callers.
3. Run the test again and read a GREEN result. Run the focused regression lane required by the repository.
4. Refactor only while those checks stay green. Keep tests and implementation in the same commit.

If implementation came first, preserve invested work, restore the pre-change behavior reversibly in an isolated control, and demonstrate the test failing there before treating it as a regression. Never delete unreviewed or unpushed work to manufacture a clean start.

A concurrency reproduction must use the faulty transaction shape: stale reads, autocommit versus atomic writes, and the production backend's serialization. A guard reproduction must cover missing or unreadable input as well as rejected input; an empty fallback must not become permission to claim or proceed.

Assertions must observe the contract, not a mock calling another mock or an outcome guaranteed even by the defect. Restore the defect as a control if the regression's value is uncertain. Keep each test for a distinct failure mode; remove redundant permutations once their coverage is proved equivalent.

For an authoritative reference, compare every fixed value, not a sample. Run new tests locally and inspect their output before commit or push; CI is additional proof. A failed check is work to fix, never a reason to skip, invert, suppress or lower the check.
