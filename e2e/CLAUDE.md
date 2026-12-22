# e2e — local conventions

See the root [`CLAUDE.md`](../CLAUDE.md) for the code-quality bar. This file adds only what is specific to `e2e/`.

- **Load `/t3:e2e` before working here.** It covers Playwright test writing, running, visual snapshots, evidence posting, and the pre-push visual QA gate.
- **Full worktree per PR (non-negotiable).** Each PR under test gets its own backend + frontend via `t3 <overlay> worktree provision` + `t3 <overlay> worktree start`. Never mix one worktree's backend with another's frontend; never hand-patch an incomplete worktree — delete and recreate.
- The done-check run is `t3 teatree e2e run <work-item> --target local [--no-docker]`: it runs `pytest e2e/dash --ds=e2e.dash.settings -n0 -p no:randomly -p no:cacheprovider`, the suite an instance working on teatree declares in its `e2e_repos` setting (`runner = "project"`, `targets = ["local"]`).
- **CI runs `e2e/dash` in the `dash-e2e` job** (`.github/workflows/ci.yml`) on every pull request, in headless Chromium. `test_layout.py` audits every page at 375x812 and 1440x900 against the longest labels `seed_layout` plants; its `LayoutAudit` (in `layout_audit.py`) fails on sideways page scroll, an element wider than its own box and text drawn over text, and its control tests prove each detector fires on an injected defect. A new field a dashboard page shows is added to `seed_layout` in the same change.
- **`e2e/dash` runs on PostgreSQL.** `--ds=e2e.dash.settings` takes the server `FACTORY_TEST_DB_URL` names; the lane creates a scratch database there and drops it when it stops (`serve.py` for visual QA, `teatree_visual_qa_<id>`), and never opens the control database.
- **`e2e/browser` is `t3 browser`'s real-browser lane** — a headless Chromium driven through the CLI against a local broken page; no CI job runs it. Locally it needs Playwright's `chromium-headless-shell` (`t3 doctor check --repair`). Assertions go through `e2e/browser/pom.py`, which raises `AssertionError` naming the evidence.
- **The pictures of a run are its evidence.** Teatree has no deployed test site: the suite serves the branch's own dashboard with seeded data, and that run at the pull request's head is the proof. A spec saves each state it asserts with the `picture` fixture (phone and laptop, light and dark); `e2e run` collects them.
- **Never blindly accept snapshot baselines** — verify the captured PNG shows the asserted state before updating (`/t3:e2e` visual QA gate).
- **On a host Playwright has no browser build for, name an installed chromium** via `E2E_CHROMIUM_EXECUTABLE`. `playwright install` refuses on an unrecognised platform — and *exits 0 while printing `Failed to install browsers`*, so never gate provisioning on its exit code. CI leaves the variable unset and launches Playwright's own browser:

  ```bash
  E2E_CHROMIUM_EXECUTABLE=/snap/chromium/current/usr/lib/chromium-browser/chrome \
    uv run pytest e2e/dash --ds=e2e.dash.settings
  ```

  One spec depends on the host rather than the browser: `test_admin_index_loads_clean` fails against a full chromium because it requests `/favicon.ico` (404) while CI's `chrome-headless-shell` never does.
