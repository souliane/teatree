---
name: systematic-debugging
description: Investigate a failure or unexpected behavior by reproducing it, tracing its cause, testing one hypothesis, and verifying the repair.
compatibility: Linux, any repository supported by TeaTree.
requires:
  - test-driven-development
eval_exempt: Methodology prose; deterministic loading and dependency contracts are tested in tests/teatree_seam_default/test_owned_methodology_skills.py.
metadata:
  version: 0.0.1
---

# Diagnose before repairing

Read the complete failure, its command, target, head and stack trace. Separate observations from hypotheses; cite the artifact behind a causal claim.

1. Reproduce the symptom with the smallest faithful input. If it is intermittent, collect enough evidence to locate the divergence before editing.
2. Inspect recent changes and a working example. Trace the failing value back through every producer and consumer, checking configuration and environment propagation at each boundary without printing secrets.
3. State one falsifiable explanation and the experiment that would distinguish it from alternatives. Change one variable and read the result; a failed hypothesis sends you back to the evidence.
4. Write an observable regression and run it RED on the defect. Repair the originating cause, then run it GREEN with the affected checks.
5. Re-run the original trigger and report the evidence and remaining limits.

Do not stack speculative patches. If repeated fixes reveal new coupling, stop patching and reassess the component boundary and transaction model. Ask about a costly architectural decision only after showing the evidence, alternatives and recommendation.

Use the repository's supported runner and environment. A missing tool, unreadable dependency or broken fixture is a separate observed failure; it does not establish the product's cause and never counts as a passing verification.
