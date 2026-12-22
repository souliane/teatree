# The reproducible dual-env recipe

The mechanics behind `/t3:e2e` § "Dual-Env Testing".

1. **Scaffold visibility only.** When the local database does not let the test user see the target record, add the minimal, idempotent, local-only links that make it visible, after an explicit user ruling the first time. Never synthesize or touch the thing under test: the asserted value comes from the real code path.
2. **Pick a deterministic endpoint.** Every call of a run reaches the same backend. For the **`local` target the runner exports `COMPOSE_PROJECT_NAME`** (the resolved worktree's compose project), so a bare `docker compose port` or `docker compose exec` run from the backend repo reaches that stack with no spec change.
