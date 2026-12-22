---
name: verification-before-completion
description: Verify a completion, fix, passing check, or review-ready claim against fresh evidence before reporting or publishing it.
compatibility: Linux, any repository supported by TeaTree.
requires:
  - rules
eval_exempt: Methodology prose; deterministic loading and dependency contracts are tested in tests/teatree_seam_default/test_owned_methodology_skills.py.
metadata:
  version: 0.0.1
---

# Verify a result

Make each claim no stronger than the evidence read for its current target and head.

1. Name the claim and the command or live artifact that could disprove it.
2. Run the complete relevant check on the actual tree or deployed environment. Preserve its exit status; a pipeline's last command can hide a failure.
3. Read the output, failure counts, and measured head. An invocation that errors, times out, collects nothing, or cannot read its input proves no success.
4. Compare the evidence with every acceptance criterion. A passing subset establishes only that subset.
5. Report the result with its command, target and head, and any remaining work. Re-run affected checks after changing the measured tree.

Tests establish behavior; lint establishes lint compliance; neither substitutes for a build, deployment, review, or live-state read. Re-read a remote mutation before reporting it landed. Inspect a delegate's actual diff and results before using its report as evidence.

For a regression, observe the test fail on the defect and pass after the fix. If the test stays green with the defect restored, correct the test. A guard must also fail when its required input is unavailable.

Missing evidence is an incomplete result. A measured failure stays a failure even when other checks are unavailable. Never relabel either as green, waive a gate, or publish a completion claim based on confidence.
