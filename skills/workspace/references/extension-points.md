# Extension Points — OverlayBase API

Project-specific behavior lives in overlay packages. An overlay is ONE class: it subclasses `OverlayBase`, which inherits one hook class per concern, and overrides the hooks it answers. Every hook is called as `overlay.<hook>(...)`, with NO `get_` prefix on the concern hooks.

- `overlay.config` — `OverlayConfig` instance (credentials, URLs, labels, settings)
- `MetadataHooks` — CI, PR, skills, tool commands (`teatree.core.overlays.metadata`)
- `ProvisioningHooks` — worktree setup + environment (`teatree.core.overlays.provisioning`)
- `RuntimeHooks` — running services, tests, readiness probes (`teatree.core.overlays.runtime`)
- `E2eHooks` / `ReviewHooks` / `ConnectorHooks` — the E2E, review, and connector concerns
- `OptionalHooks` — hooks only some overlays answer; the shipped default is `None`, so a call site reads `overlay.<hook>` and skips it when unset

`src/teatree/core/overlay.py` carries the current hook list. `e2e_preflight` (E2E) and `connector_preflight` (connectors) are the two preflight hooks.

## Architecture

```
OverlayBase(ProvisioningHooks, RuntimeHooks, E2eHooks, ReviewHooks, ConnectorHooks, MetadataHooks, OptionalHooks)
  ├── config: OverlayConfig       (settings_module + DB overlays-registry overrides)
  │     ├── get_gitlab_token()     (dynamic from *_PASS_KEY convention)
  │     └── ...
  ├── MetadataHooks         (get_skill_metadata, get_ci_project_path, ...)
  ├── ProvisioningHooks     (env_extra, db_import_strategy, symlinks, health_checks, ...)
  ├── RuntimeHooks          (run_commands, verify_endpoints, readiness_probes, ...)
  ├── E2eHooks              (env_extras, playwright_args, scenarios, e2e_preflight, ...)
  ├── ReviewHooks           (can_auto_merge, classify_customer_display_impact, ...)
  ├── ConnectorHooks        (connector_preflight, mcp_tool_group)
  └── mandatory hooks       (on OverlayBase)
        ├── get_repos()
        └── get_provision_steps()
```

## OverlayConfig Methods (credentials & settings)

Settings are defined in `overlay_settings.py` and overridden per-user in the DB `overlays` registry row.

| Method / Attribute | Source | Purpose |
|---|---|---|
| `get_gitlab_token()` | `GITLAB_TOKEN_PASS_KEY` | GitLab API authentication |
| `get_gitlab_username()` | `GITLAB_USERNAME` | PR author filtering |
| `get_slack_token()` | `SLACK_TOKEN_PASS_KEY` | Slack notifications |
| `get_review_broadcast_channels()` | the overlay's channel constants | Channels colleagues broadcast review asks in; a request's own channel is `ReviewHooks.review_route(slug)` |
| `gitlab_url` | `GITLAB_URL` | GitLab instance base URL |
| `known_variants` | `KNOWN_VARIANTS` | Multi-tenant variant list |
| `pr_auto_labels` | `PR_AUTO_LABELS` | Labels applied to new PRs |
| `pr_auto_reviewers` | `PR_AUTO_REVIEWERS` | Reviewers set when the PR is opened, on bot-authored repos only |
| `frontend_repos` | `FRONTEND_REPOS` | Repos that need E2E tests |

## MetadataHooks Methods (CI, PR, skills)

| Method | Default | Override for... |
|---|---|---|
| `work_item_return_lines()` | `()` | Extra work-item answering brief lines for this overlay |
| `get_followup_repos()` | `[]` | Repos to sync PRs from |
| `get_issue_repos(issue_url)` | `[]` | Repos hinted for one issue; empty leaves them to the agent, who names them |
| `get_issue_tracker_projects()` | `[]` | Issue-only tracker projects whose assigned issues are read beside the owned repos |
| `get_skill_metadata()` | `{}` | Skill delegation and phase mapping |
| `get_ci_project_path()` | `""` | CI project path for pipeline triggers |
| `get_e2e_config()` | `{}` | E2E test runner configuration |
| `get_tool_commands()` | `[]` | Overlay-specific CLI tool commands |

## OverlayBase Hooks (mandatory + repo identity)

| Method | Default | Override for... |
|---|---|---|
| `get_repos()` | abstract | Repos to create worktrees for |
| `get_provision_steps(wt)` | abstract | Post-setup steps (migrations, fixtures) |
| `get_workspace_repos()` | `get_repos()` | Repos available in the workspace |

## `ProvisioningHooks`

| Method | Default | Override for... |
|---|---|---|
| `env_extra(wt)` | `{}` | Extra env vars for worktree processes |
| `db_import_strategy(wt)` | `None` | DB import method (dslr, dump, none) |
| `db_import(wt, *, ...)` | `False` | Execute DB import for the worktree |
| `post_db_steps(wt)` | `[]` | Post-DB-import steps (migrate, seed) |
| `reset_passwords_command(wt)` | `None` | Reset dev passwords |
| `envrc_lines(wt)` | `[]` | Lines for `.envrc` (direnv) |
| `symlinks(wt)` | `[]` | Symlinks from main repo to worktree |
| `services_config(wt)` | `{}` | Docker/background services to start |
| `compose_file(wt)` | `""` | docker-compose file path |
| `base_images(wt)` | `[]` | Docker base images shared across worktrees |
| `docker_services(wt)` | `set()` | Services that MUST run in Docker |
| `health_checks(wt)` | default set | Post-provision invariants |
| `cleanup_steps(wt)` | `[]` | Steps when cleaning up a worktree |

## `RuntimeHooks`

| Method | Default | Override for... |
|---|---|---|
| `run_commands(wt)` | `{}` | Dev server commands (backend, frontend) |
| `pre_run_steps(wt, service)` | `[]` | Steps before starting a service |
| `test_command(wt)` | `[]` | Test suite command |
| `lint_command(wt)` | `[]` | Lint command |
| `verify_endpoints(wt)` | `{}` | Health check URLs for running services |
| `readiness_probes(wt)` | `[]` | Post-start runtime probes (gate `→ ready`) |

## Steps where runs write the checkouts

The four step hooks (`get_provision_steps`, `post_db_steps`, `pre_run_steps`, `cleanup_steps`) return
`ProvisionStep` items: code the factory calls. A run pod cannot run it (it has no control database), so a control-plane
role refuses any `ProvisionStep` before a step starts.

## A project's database where runs write the checkouts

A control-plane role never imports a project's database. Where the instance deploys the
`run-database` component (`FACTORY_RUN_DATABASE` set to its PostgreSQL major), each run pod holds a server of its
own: `t3 <overlay> run tests` runs the tests it is named there, on test databases restored from one DSLR snapshot of the
migrated reference (the checkout's dump and newer migrations, built once per migrations fingerprint). The quality tools a
role hands to a run pod are refused for such a project: only `t3 <overlay> run tests` is given the server's address and login.
Provisioning then reports `db_import` as skipped and runs neither the post-DB
steps nor the password reset; `t3 <overlay> db refresh`, `restore-ci`, `migrate-app` and `reset-passwords` say where the
database lives. Without the component, an instance whose run pod template names one shared server (`POSTGRES_HOST`,
`POSTGRES_PORT`, with `POSTGRES_USER` and `POSTGRES_PASSWORD` or the test server's development login) has each run
build its test databases there under the server's advisory lock and drop them when its `run tests` ends; a role
leaves a declared project database to run pods only when its own configuration names that server too. With
neither, that work is refused with what is missing. Services, compose files and containers (Redis included) are not
started in run pods.

Add an `overlay_settings.py` module (Django-style constants) yourself when you want file-authored config defaults, or set them in the DB `overlays` registry row.

Core loads one overlay, the built-in default named by `teatree.config.discovery.BUILT_IN_OVERLAY`; there is no entry
point to register.

## Settings Resolution Order

1. `overlay_settings.py` constants (code defaults)
2. The DB `overlays` registry row for `<name>` (user overrides) — never a credential's `pass` entry
3. `*_PASS_KEY` convention auto-generates `get_*()` methods reading from `pass` store; the entry each reads
   resolves per venue from its own `<credential>_pass_key` `ConfigSetting` row (overlay scope, then global),
   then the `*_PASS_KEY` constant; `mcp__teatree__config_setting_get` reports which one answered
