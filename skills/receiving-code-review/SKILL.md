---
name: receiving-code-review
description: Evaluate review feedback against the code and requirements before changing behavior; verify accepted fixes and explain evidence-based disagreement.
compatibility: Linux, any repository supported by TeaTree.
requires:
  - verification-before-completion
eval_exempt: Methodology prose; deterministic loading and dependency contracts are tested in tests/teatree_seam_default/test_owned_methodology_skills.py.
metadata:
  version: 0.0.1
---

# Turn feedback into verified changes

Read the complete review round before editing. Identify each requested behavior, its evidence, affected callers and the current reviewed head. Resolve ambiguity in related findings before implementing a partial interpretation.

For every finding, check the actual implementation, requirements, compatibility constraints and existing tests. Feedback is a technical claim to evaluate, not authority to weaken a gate or contradict the owner's settled scope.

- Accept a correct finding, reproduce the failure and fix its cause with a focused regression.
- Explain a disagreement with concrete code or executed evidence; correct your own position when that evidence changes it.
- State what cannot be verified and gather the missing evidence. Ask only when intent, authorization or a costly design choice remains undecidable.

Handle blocking findings before proceeding to delivery. Respect the repository's batching and publishing rules: inspect the entire round, verify the accepted changes, then publish the batch and re-read it before claiming remote fixes.

Reply in the original discussion. State the behavior changed, its test and measured head. Resolve a fix thread only after its fix is visible remotely and the repository permits resolution. Leave disagreement or unanswered questions visible. Use a technical acknowledgement; do not substitute praise or agreement for verification.
