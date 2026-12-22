---
name: writing-plans
description: 'Plan a change with multiple steps before implementation: scope, files, integration seams, acceptance scenarios, verification, and handoff.'
compatibility: Linux, any repository supported by TeaTree.
requires:
  - architecture-design
eval_exempt: Methodology prose; deterministic loading and dependency contracts are tested in tests/teatree_seam_default/test_owned_methodology_skills.py.
metadata:
  version: 0.0.1
---

# Plan an implementable change

Read the live requirement, current implementation, prior work and repository conventions. Reuse the assigned branch and existing work; state assumptions that the sources cannot settle.

Write a visible plan before edits or delegation. Keep related work on one ticket and one merge request. Only the owner decides a costly scope or architecture choice; resolve ordinary implementation details yourself.

For each target record:

- Intended behavior and the exact state that makes acceptance fail; pair an absence check with positive evidence of the feature.
- Files to create or change, their responsibilities, and each producer-to-consumer seam. Identify all callers before tightening a shared contract.
- Existing behaviors that must survive a replacement, including degraded paths and safety refusals.
- A sequence of small steps: observable failing test, minimum implementation, focused green checks, cleanup and integration verification.
- Exact test commands and expected results, including behavior-level acceptance scenarios for a visible change and the required CI-equivalent gate command.
- Open questions and assumptions with their disposition, dependencies, and the result the next worker must return.

A ticket's plan is recorded on the ticket (the planner returns it as `plan_text`), not in a repository file; a plan file needs the owner's approval first (`AGENTS.md`). Keep scratch design notes out of the commit unless the repository or owner asks for them. Do not invent APIs or leave placeholders that conceal a design decision.

Check each requirement against the plan before coding. If a seam or requirement changes, revise the plan and its verification together. Continue within the authorized task; do not ask again for an implementation choice already settled by the request.
