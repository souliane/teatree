# Loop roster

Generated from shipped source declarations.

| Loop | Cadence seconds | Purpose |
| --- | --- | --- |
| `inbox` | 60 | Drains inbound Slack mentions, DMs, review-intent and RED-CARD reactions (plus the Notion view) into the DB every 1m and routes them. |
| `resource_pressure` | 60 | Auto-frees host disk and RAM when they cross the pressure threshold; checks every 1m on its own ~5m internal cadence. |
| `snapshot_warmer` | 86400 | Refreshes each overlay-declared reference DB's DSLR snapshot out-of-band once a day so a ticket-critical-path provision never pays the slow restore+migrate path. |
| `dispatch` | 900 | Runs the always-on global scanners every 15m: dispatches pending headless Tasks to phase sub-agents, ingests incoming events, redelivers undelivered notifies, and posts owner questions. |
| `tickets` | 3600 | Scans the local Ticket DB and each code host hourly — surfacing active and stale tickets, dispositioning issues, and marking completed ones. |
| `review` | 900 | Reviews open PRs every 15m and posts inline findings via t3:reviewer — your OWN PRs always (per-SHA deduped), plus colleague-authored PRs. The away-gate never skips it (colleague_facing = false), so the code review keeps going while the admin is unreachable. |
| `ship` | 900 | Sweeps your own-authored + same-repo open PRs every 15m: folds in approvals/CI, arms the cold review, and executes the keystone merge (consumes the control plane's MergeClear). Runs under autonomous_away so the merge path never starves. |
| `followup` | 1800 | Intakes newly-assigned issues (auto-starting ready ones) and fires the review-request nag every 30m. |
| `issue_implementer` | 1800 | Discovers and claims admitted backlog issues to auto-implement, kicking off the maker pipeline; every 30m. The active preset decides whether it runs. |
| `housekeeping` | 3600 | Hourly: pulls each overlay's main clone, reconciles the ticket board against forge truth and reads the core clone for loose reference-ratchet pins; every 2h it also resolves the owner's DM threads that no longer need them. In the token-outage preset it runs the ratchet read alone. |
| `arch_review` | 86400 | Dispatches a sub-agent at 04:00 to run a holistic, codebase-wide architectural review via the architectural-review skill; the scanner enforces a 168-hour cadence and a 25-merge backstop, so this row is only how often that gate is CHECKED — and, because a failed review leaves that clock untouched, how soon a failed one retries. |
| `dogfood` | 86400 | Runs the overlay provisioning smoke test once a day to catch broken worktree setup. |
| `db_backup` | 86400 | Backs up teatree's own control DB at 02:00 and prunes past the keep-last-N-days retention; this row IS the cadence. |
| `backlog_sweep` | 86400 | Daily backlog work: groups related issues into an existing host (closes nothing for real, and a close always asks first); auto-closes high-confidence DEAD backlog issues (already-shipped / duplicate / obsolete), only for t3-teatree owned repos, bounded per tick; and assesses open needs-triage issues into keep/close/needs-info cards that act only on a per-item answer. |
| `news` | 86400 | Fires the daily news-scan task at 08:00 to surface relevant external releases and improvement ideas. |
| `dream` | 86400 | Runs the nightly memory-consolidation pass at 03:00 — cross-link, merge, reindex MEMORY.md, decay — off the live tick. |
| `directive_loop` | 3600 | Hourly, off the live tick: interprets up to 25 captured owner directives per pass once they answered always, admits them on that answer, then advances one admitted directive one step (implement, configure, verify, keep-only-if-verified, else human-asked revert); the execution arc additionally needs trusted score signals. |
| `docs_refresh` | 604800 | Refreshes at most five possibly stale documentation pages through writing-docs and the normal draft PR path; an empty stale set runs no model. |
| `evals` | 86400 | Runs the behavioral evals at 05:00 on the factory, never in a CI job: the full baseline on Mondays, the clean-room smoke shard the other days; results go to the eval history, and a red or empty run is reported once to the admin channel. |
| `smoke_short` | 86400 | Runs the short smoke tier at 01:00: scripted steps with no person and no merge, rolled back so they keep no row; a failed step files one fix ticket that says it ran on a schedule. |
