# Agent roster

Generated from shipped source declarations.

| Agent | Purpose | Skills |
| --- | --- | --- |
| `answerer` | Drafts a reply to an inbound question, DMs the user for approval, and posts on confirmation. Spawned by the loop when a question intent is routed to the answering phase. | rules, workspace, platforms, answerer, coordinating |
| `bughunter` | Hunts for latent bugs across the codebase, then verifies each candidate before reporting. Dispatched by the control plane for bughunt tasks. | rules, debug, code |
| `coder` | Implements features and fixes using TDD methodology. Dispatched by the control plane for coding tasks. | rules, workspace, architecture-design, code |
| `coordinator` | The factory's one coordinator in Slack: a long-running session that every admin message reaches, from any thread or channel. It reads the state of every task and agent, delegates to sub-agents and tasks, and answers in its own words. | rules, workspace, platforms, coordinating |
| `debugger` | Troubleshoots and fixes errors, crashes, and broken functionality. Full edit access for applying fixes. Dispatched by the control plane. | rules, workspace, debug |
| `e2e-review` | Reviewer-side quality gate for Playwright E2E specs and plans. Read-only analysis; gates the e2e author's spec and returns a PASS/HOLD verdict with a punch-list of findings. Spawned for the e2e_reviewing phase. | rules, platforms, e2e-review |
| `e2e` | Runs Playwright E2E tests, writes new tests, manages visual snapshots, and posts testing evidence. Dispatched by the control plane for E2E tasks. | rules, workspace, test, e2e, platforms |
| `escalation-composer` | Reads one EscalationRequest's structured facts and composes the question and why sentence for an owner card. Spawned by raise_card when a situation's self-resolver cannot decide it alone. | rules, escalation-composer |
| `followup` | Daily follow-up — syncs MR status and checks ticket gates. It never reminds reviewers: the review nag does. Read-only with Bash for API calls. | rules, platforms, checking |
| `planner` | Reads the ticket, the codebase, and any constraints, then produces a concrete implementation plan stored as a PlanArtifact. Dispatched by the control plane for planning tasks before coding begins. | rules, workspace, architecture-design |
| `review-request` | Requests human review for a ready PR — discovers the open PR, validates metadata, checks for duplicate requests, posts to the review channel. Read-only on the codebase. Spawned for the requesting_review phase. | rules, platforms, review-request |
| `reviewer` | Reviews code for correctness, style, and architecture. Read-only analysis with git and lint access. Dispatched by the control plane. | rules, platforms, review, code |
| `scanning-news` | Scans today's AI newsletters for teatree improvements and returns checked article decisions for the server to settle. Spawned by the loop for the daily scanning-news cadence. | rules, workspace, platforms, scanning-news |
| `shipper` | Commits, pushes, creates merge requests, and monitors pipelines. Dispatched by the control plane for delivery tasks. | rules, workspace, platforms, ship, review-request |
| `tester` | Runs tests, analyzes failures, writes missing tests, and validates CI pipelines. Dispatched by the control plane for testing tasks. | rules, workspace, test, platforms |
| `ticket-assessor` | Checks one ticket before an admin is asked to start, resume or carry on its work: does it still make sense, what is already done, what is missing, and what outside it holds it up. Spawned by the check before asking; read-only, it returns a verdict and never acts. | rules, ticket-assessor |
| `triage-assessor` | Assesses OPEN needs-triage issues and returns a keep/close/needs-info recommendation per issue behind the ask-gate. Runs shell-denied and never acts. Spawned by the loop for the triage-assessor cadence. | rules, platforms, triaging-issues |
