# Package map

Generated from shipped source declarations.

| Package | Layer | Purpose |
| --- | --- | --- |
| `src/teatree/agent_sandbox/` | interface | An agent run's sandbox: dispatching one run to its own pod, the bridge back to the worker, and its guards. |
| `src/teatree/agents/` | domain | TeaTree agent integration Django app. |
| `src/teatree/approvals/` | interface | Who approved what: owner, admin, colleague and operator approvals and the merge scopes they grant. |
| `src/teatree/backends/` | domain | External TeaTree backend clients. |
| `src/teatree/boot/` | interface | Instance start-up: converging the instance configuration, the agent home and the commit identity. |
| `src/teatree/box_probe/` | interface | Health rows only the running worker can answer: connectors, credentials, skills, loops and forge reach. |
| `src/teatree/brief_fencing/` | interface | Fencing untrusted text in agent briefs and in the results a run hands back. |
| `src/teatree/browser/` | integration | Headless Playwright browser driving: the per-worktree ``t3 browser`` session and its evidence. |
| `src/teatree/cleanup_proof/` | interface | Proof that nothing unshipped is removed with a checkout, for every path that removes one. |
| `src/teatree/cli/` | interface | TeaTree CLI — single ``t3`` entry point for all commands. |
| `src/teatree/colleague_review/` | interface | Review requests to colleagues: the first request, reminders, re-requests and live review comments. |
| `src/teatree/config/` | platform | TeaTree configuration. :mod:`teatree.config.facade` holds the package's names; the first read of one loads it. |
| `src/teatree/core/` | domain | TeaTree core Django app. |
| `src/teatree/dash/` | interface | First-party admin dashboard app served by the ``t3 admin`` gunicorn process. |
| `src/teatree/db/` | platform | The control database backend: Django's PostgreSQL engine behind the one URL setting. |
| `src/teatree/eval/` | integration | Behavioral evals — runtime checks on agent behavior via the Agent SDK. |
| `src/teatree/forge_client/` | interface | Reading from the forge: merge requests, issues, branches and downloads through one trusted client. |
| `src/teatree/forge_identity/` | interface | Forge identity: which token acts for a forge action, the person's own or the bot's, and why. |
| `src/teatree/forge_writer/` | interface | The forge writer: the one process that holds the write credentials and performs forge writes under its rules. |
| `src/teatree/forge_writes/` | interface | Forge write requests: the route table, the guard and the receipts every write goes through. |
| `src/teatree/google_tokens/` | interface | Short-lived Google credentials for existing factory services, separate from model routing. |
| `src/teatree/hooks/` | platform | Pre-publish enforcement primitives consumed by the PreToolUse hook chain. |
| `src/teatree/incidents/` | interface | A self-improve incident is repaired first and the owner hears of it only if it stays open past a wait. |
| `src/teatree/llm/` | foundation | Provider-neutral LLM plumbing. |
| `src/teatree/loop/` | orchestration | The machinery one loop tick runs on — not the loops themselves. |
| `src/teatree/loops/` | orchestration | Per-domain mini-loops and their deterministic control plane. |
| `src/teatree/mcp/` | integration | Teatree's structured-search + gate-preserving-write MCP server. |
| `src/teatree/merge_critic/` | interface | The merge critic: a second opinion on a change before it merges, with its rounds and refusals. |
| `src/teatree/merge_gates/` | interface | The gates a merge request passes before it merges: CI evidence, end-to-end needs and reviews. |
| `src/teatree/messaging/` | integration | Messaging egress helpers that sit above the raw backend transports. |
| `src/teatree/mutant_table/` | interface | The mutant table: which mutants the tests kill, and the advisory that reads it for a change. |
| `src/teatree/notion_snapshot/` | interface | Capture Notion pages over time and diff the captures. |
| `src/teatree/operators/` | interface | An instance's operators: the first admin, the sign-in backends and operator identity. |
| `src/teatree/ops/` | interface | The operations Django app: models, management commands and templates of a running instance. |
| `src/teatree/outlook/` | interface | Reading a person's own Outlook mail and calendar with their own connection. |
| `src/teatree/owner_asks/` | interface | Questions to the owner: recording them, delivering them as cards, their answers and the follow-up. |
| `src/teatree/provisioning/` | platform | Declared-dependency provisioning: enumerate the mandate, probe it, install it. |
| `src/teatree/quality/` | foundation | Architectural anti-pattern catalog — the single source of truth. |
| `src/teatree/scorecard/` | interface | Per-ticket and per-merge-request scorecards: how much of the lost time is the factory's own. |
| `src/teatree/seam_default/` | interface | The settings seam's default: the composed overlay class, its config hooks and the leaf modules they read. |
| `src/teatree/secret_store/` | interface | Reading secrets: the factory and user secret registry, the secret ids and the mounted secret directory. |
| `src/teatree/secret_writer/` | interface | The secret writer: the one process that stores a person's own secret, in the cluster or another store. |
| `src/teatree/session_guard/` | interface | The agent session guard: which commands a session may run and what each may reach. |
| `src/teatree/skill_support/` | platform | Skill metadata, loading policy, dependency resolution, and schema validation. |
| `src/teatree/slack_bot/` | interface | The Slack bot: posting messages and listening for events. |
| `src/teatree/slack_catchup/` |  | Slack listener-downtime catch-up: replay what Slack holds since the listener was last alive. |
| `src/teatree/smoke/` | interface | The smoke ticket: the checks that prove a running instance works end to end. |
| `src/teatree/source_activity/` | interface | Activity on watched sources: forge events and pollers turned into findings and job reactions. |
| `src/teatree/started_tickets/` | interface | Every started ticket is either working, waiting with a reason, or chased. |
| `src/teatree/templates/` | foundation | Templates for the application interface and overlay scaffolding. |
| `src/teatree/ticket_database/` | interface | Per-ticket databases on the shared database service: test databases, templates and reclaiming them. |
| `src/teatree/ticket_intake/` | interface | Ticket intake: routing new work, deciding when it may start, and handing over a backlog. |
| `src/teatree/user_secrets/` | interface | A person's own connections: connecting tokens, consent and the pages that guide them. |
| `src/teatree/utils/` | foundation | TeaTree internal utility modules. |
| `src/teatree/verification/` | foundation | Deterministic existence checks for cited external sources. |
| `src/teatree/webhook_receiver/` | interface | The public webhook receiver: it takes only signed deliveries of the forges an instance names. |
