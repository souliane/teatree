# BLUEPRINT Appendix — Configuration

Detail behind BLUEPRINT.md §10. Consumer cross-references such as `BLUEPRINT §10.1` (the config store, slack-bot setup)
resolve here.

## 10. Configuration

### 10.1 Configuration store

Every operational setting lives in the factory DB — the `ConfigSetting` store — set with
`t3 <overlay> config_setting set <key> <json>`, at the one global scope. There is no config file to edit.
A set or clear (CLI and dashboard) also folds the overlay-scope rows still stored for that key, and `get` and the
dashboard show the value the active overlay's resolver serves, so a stored overlay row never shadows a write.
The definition registries (`REGISTRY_SETTINGS`: `overlays` and `e2e_repos`) are DB-home too, one JSON-dict row each,
so the factory boots fully from the DB. `config_setting export` / `import` are a byte-stable round-trip interchange
(§10.7).

Setting bounds, the audit row behind every change (`config_setting set` / `clear` print the previous value,
`t3 <overlay> notify digest` lists recent changes, the doctor drift check names the writer) and the refusal of writes
from review sessions are described under [config writes](#detail-f103416d400d); verification scripts that change
settings use a private test database. Doctor also lists stray overlay-scoped rows for keys with no shipped default. The
24-hour watchdog default requires a 48-hour claim drive-marker grace (twice the watchdog window); after a hard kill, a
reused process id can delay reclaim for up to that grace. The in-session claim lease remains three hours.

The keys and value shapes below are illustrative; set each one with `config_setting set`. The `[table]` syntax only
shows how a key is scoped (`[teatree]` = global, `[overlays.<name>]` = that overlay):

```toml
[overlays.myproject]
path = "~/workspace/myproject"
code_host = "gitlab"                       # "gitlab" | "github"; empty reads both, GitLab first
messaging_backend = "slack"                # "slack" | "noop" (default)
slack_token_ref = "teatree/slack/myproject"   # `pass` entry prefix; -bot and -app suffixes resolve the two tokens
user_token_ref = "slack/user-oauth-token"  # optional; full `pass` path of the human's xoxp token (Slack-Connect posts and reactions)
slack_user_id = "U01ABCD1234"              # my Slack user ID (used to filter mentions/DMs)

# External Playwright E2E repos for `t3 <overlay> e2e external --repo <name>`: one checkout per ref under
# ~/.local/share/teatree/e2e-specs/<name>/<ref-slug>/; `--branch <name>` (alias `--ref`) overrides `branch`.
# With exactly one entry, the built-in overlay runs it as its own suite (`e2e run`, test plans), its project path
# taken from the `repos` row of the same name. A repository the `repos` row declares is cloned from its project path
# when no local clone exists.
[e2e_repos.my-service]
url = "git@gitlab.com:org/my-service.git"
branch = "feature/e2e-tests"
e2e_dir = "e2e"  # subdirectory containing playwright.config.ts (default: "e2e")
targets = ["local"]  # where a changed spec's run counts, some of dev, qa and local (default: dev or qa)
```

A pytest browser suite inside its own repository says so, with its Django settings and arguments; its `test_*.py` files
under `e2e/` are the specs, and a run collects the pictures they save in `T3_E2E_ARTIFACTS_DIR`:

```toml
[e2e_repos.my-app]
url = "https://github.com/org/my-app.git"
branch = "main"
runner = "project"
e2e_dir = "e2e/pages"
settings_module = "e2e.settings"
pytest_args = "-n0"
targets = ["local"]
```

A run pod reads no database: the worker writes the suites into the run's snapshot, and `t3 <overlay> e2e run` reads them there
(`config/run_snapshot.py`).

`targets` is for a project without a deployed test site: its changes are proved on the stack a run starts. When several
suites are declared, they must name the same targets, otherwise no run counts.

One suite can declare a `modes` table with a comment marker and the modes it serves. The marker must appear on
a line in a source comment. Markers in strings and template text have no effect.

```toml
[e2e_repos.my-service.modes]
marker = "@runs-on"
served = ["dev", "qa"]
```

If a changed spec at the published head excludes every served mode of a required leg, its request gets a
coding task naming that leg. If the source could not be inspected, the browser runner still determines
the outcome. The task belongs to the published request, checkout and head. A browser run is queued once the
runnable spec is published.

A note about an outside block can release review only for its verified open request and head. A recorded run in that
repository on the same forge takes precedence. Legacy runs can still count when their published note identifies that
repository. A historical head-only login refusal can still stop retries if the ticket has a single open request verified
at that head.

For `e2e in-tree`, a filter that matches a registered spec uses that spec's suite directory,
including when `--config` overrides the config. A directory filter with no registered match uses
the overlay's E2E directory with the explicit config. A filter is refused if the registry could not be read.

```bash
t3 <overlay> config_setting set active_loop_schedule '"standard"'
t3 <overlay> config_setting set review_auto_daily_cap 5
t3 <overlay> config_setting set mr_reminder '{"default_channel":"C_FALLBACK","channels":{"<owner>/<repo>":"C_TEATREE"}}'
t3 <overlay> config_setting export [--output dump.toml]  # dump the store to a TOML backup (stdout default)
t3 <overlay> config_setting export --default-keys-only --include-defaults      # the defaults.toml shape
t3 <overlay> config_setting export --include-private --output backup.toml  # full backup, private rows included
```

**Cross-repo "my open MRs" reminder** (`t3 <overlay> mr_reminder preview|send`): lists the user's open MRs/PRs across
every repo one code-host token can see (across `user_identity_aliases`, the owner's forge handle and the merge-pool
holder, deduped by URL) and posts one message per channel of the `mr_reminder` map. The most specific repo pattern wins
(`teatree.hooks._repo_visibility.slug_namespace_matches`); an unmatched MR goes to `default_channel`, or nowhere when it
is empty. Posts go through the on-behalf egress chokepoint (`OnBehalfSlackEgress.post`).

**Slack bot setup** (`t3 setup slack-bot --overlay <name>`): an interactive walkthrough that scaffolds the per-overlay
Slack app and stores its tokens.

1. Print the manifest JSON (Socket Mode, `messages_tab_enabled`, `app_mentions:read`, bot events `app_mention` + `message.im` +
   `message.channels`) and open the Slack app creation page; the user creates and installs the app and generates an
   app-level token with `connections:write`.
2. Capture the bot (`xoxb-…`) and app-level (`xapp-…`) tokens into `pass` entries `<slack_token_ref>-bot` and
   `<slack_token_ref>-app`. No token is written to disk in plaintext.
3. Detect the user's Slack ID from `git config user.email`, or prompt for it.
4. Store `messaging_backend`, `slack_user_id` and `slack_token_ref` in the `overlays` registry row for `<name>`.
5. Smoke-test with a DM the user reacts to with ✅.

`--reset` rotates both tokens but skips the manifest, so it does not apply a scope change. For an existing app (a
recorded `slack_app_id`, or `--update`) the command updates the manifest in place through `apps.manifest.export` /
`apps.manifest.update`, using the org-wide config tokens in `pass` (`teatree/slack-app-config-token`,
`teatree/slack-app-config-refresh`). Slack expires the access half 12 hours after issue and mints both halves together,
so `teatree.cli.slack.config_token.ensure_fresh_config_token` rotates on age: once the recorded issue time
(`teatree/slack-app-config-issued-at`) is older than `ROTATE_AFTER` (4h), persisting the refresh half first, verifying
every write, and raising `SlackConfigTokenPersistError` rather than losing a spent pair. `t3 doctor` runs it, so a box
whose worker was down self-heals on the next session; `_export_with_rotation` is the backstop for a pair invalidated
early. A matching manifest is a no-op; otherwise the one manual step is the OAuth-consent reinstall at
`https://api.slack.com/apps/<app_id>/install-on-team`, which a scope change always needs. With no config token stored,
it prints the manifest and the manifest-editor link for a manual paste.

**One-command full setup** (`t3 setup slack-provision [--overlay <name>]`): runs the whole Slack lifecycle for one
overlay, or for every `messaging_backend = "slack"` overlay, in one idempotent pass. Per overlay it resolves the app id
(config, then the bot token, then a prompt, through `cli/slack/app_resolve`), pushes the manifest with all bot and user
scopes, prints and opens the OAuth (re)install URL (`--no-open-browser` suppresses it), joins the bot to its review
channels with `conversations.join` (a private or Connect channel prints a manual `/invite` line), provisions the bot IM
channel, and verifies the shared xoxp token carries every required scope. It never deletes credentials.

**Scope profiles.** An overlay's `slack_scope_profile` selects the bot's reach; `slack-provision --overlay <name>
--dm-only` (or `--full`) persists it before provisioning. `"full"` (the default) is the read/write-everywhere bot plus
the shared xoxp user token. `"dm_only"` is a bot that may talk only to its owner's DM: a minimal manifest (`chat:write`,
`im:*`, `reactions:*`, `users:read`, plus `channels:manage`, the only scope that lets a bot leave a public channel) with
no user scope section, no review channels and no user-token step. The socket doctor validates it against a DM-only
requirement set, and the loader builds its `SlackBotBackend` with `owner_dm_only=True`, which raises `OwnerDmOnlyError`
before any call on a write that is not a DM write or a DM open addressed to the owner or a registered operator
(`DM_WRITE_METHODS` in `backends/slack/routing.py`; every other method, `conversations.join` / `invite` / `create`
included, is refused), on a channel join, invite or create with the user's own token, and on a read outside
`READ_METHODS`. Where the user's own token is configured it stands in for the bot in colleague channels: it reads them
and places and takes back the factory's own reactions, each behind the on-behalf gate. Any other profile
value is refused: setup fails, and the runtime builds no Slack backend for that overlay. The factory's own `t3-teatree`
overlay uses `dm_only`. `FACTORY_SLACK_OWNER_DM_ONLY` pins every bot of a process to its owner alone: no operator DM,
and only the owner's input ([deployment.md](deployment.md#the-slack-owner-dm-pin)).

The Socket Mode listener (`t3 slack listen`, `t3 slack status`, `t3 slack check`) is described in
[backends-and-sync.md](backends-and-sync.md).

### 10.1.1 Per-Overlay Setting Overrides

Setting homes, the registries and the worktree root are described in
[the DB/TOML partition](#detail-f103416d400d). Each DB-home key resolves, first match wins: the `T3_*` env var (wired
one-offs in `ENV_SETTING_OVERRIDES`, for example `T3_REVIEW_SKILL`), an overlay-scoped `ConfigSetting` row, a global
row, the active overlay's `OverlayConfig` value for a key promoted to an overlay code default
(`config.overlay_code_defaults`), then the declared default (`config.effective_default`). A value left in `[teatree]` /
`[overlays.<name>]` TOML is ignored on read; `t3 <overlay> config_setting import` moves it into the store.

The overlay code default (for example `review_skill`, the `*_skill` scanner names, `mr_title_regex`) is a default, never
a pin: any DB or env value wins over it. `teatree.core` registers its provider on `config.overlay_code_defaults` at
overlay-load time; with no provider the tier is a no-op.

The store (`core.models.ConfigSetting`, `db_table=teatree_config_setting`) is the only authoritative tier below env. An
empty table resolves every key to its declared default, and the read fails safe to no overrides when Django is
unconfigured or the table is missing. The store accepts keys registered in `OVERLAY_OVERRIDABLE_SETTINGS`; a row for any
other key is ignored. The model is reached with `django.apps.apps.get_model("core", "ConfigSetting")` so the `config`
layer never imports `core`.

**One scope.** Every write addresses the global scope (`scope = ""`); the settings page and
`config_setting set|get|clear` take no overlay. An overlay-scoped row still stored is read on top of the global rows
for the active overlay (`T3_OVERLAY_NAME`, else cwd discovery, else the single installed overlay; the named-overlay path
of the loop scanners passes `overlay_name`), matched alias-tolerantly (`t3-myproject` and `myproject` are one overlay).
Uniqueness is the `(scope, key)` pair. `COLD_SETTINGS`, `COLD_HOOK_SETTINGS` and `REGISTRY_SETTINGS`
(`config/registries.py`) are read at the global scope alone, so the write seam (`ConfigSetting.objects.set_value`)
refuses an overlay scope for them.

**Writes are validated.** `config_setting set` runs the strict registry parser (a quoted `"false"` is not a bool, a
bool is not an int, a scalar is not a list) and stores the canonical parsed value, so a coercion failure at read time
means out-of-band corruption and raises naming the key. `get` names the value's source (`db` when a row exists, else
`env/default`) and also admits the registry keys.

Bootstrap settings (`DATABASE_URL`, the data dir, `DJANGO_SETTINGS_MODULE`) resolve before Django starts and are never
stored: `BOOTSTRAP_ENV_ONLY_SETTINGS` in `config/homes.py` is a typed allowlist, and a fitness function asserts it is
disjoint from `OVERLAY_OVERRIDABLE_SETTINGS`.

The Django settings modules (`teatree.settings`, the one project module, `tests.django_settings`, `e2e.dash.settings`,
`tests/integration/provisioning/_self_settings.py` and `teatree.forge_writer.settings`) are each compared with one base
module, `teatree.settings` being the root, and `tests/teatree_config/test_settings_module_parity.py` is the one list
of their intended differences in apps, middleware, tasks, templates, routers, sign-in backends and URL settings: any
other difference fails it.

The reference below is generated from shipped setting declarations. It records
the declared setting home, default and purpose without reading local overrides.

The `*_gate_enabled` kill-switch keys below disable one of the six switchable gates for recovery; every other check is always on. Per-action exceptions use the single audited `[gate-escape:<gate-id>: <reason>]` token and `t3 tool gate-escape`; the exact policy for every gate ID is in `hooks/CLAUDE.md` § "Escape markers & kill-switches". The audit must be durable before the action proceeds. Human-only gates need a matching owner grant; privacy/leak gates never accept the token.

### <a id="generated-settings-reference"></a>Shipped settings

<!-- BEGIN GENERATED: settings-reference -->
| Setting | Shipped export default | Accepted value and purpose |
| --- | --- | --- |
| `active_loop_schedule` | `""` | str — name of the weekly schedule deciding when the autonomous loops may run |
| `admin_card_channel` | Not exported | Defined by the settings declaration |
| `agent_harness` | `"claude_sdk"` | str — which agent CLI teatree drives (claude, ...) |
| `agent_harness_provider` | `"subscription_then_api_key"` | str, one of: subscription_oauth \| api_key \| subscription_then_api_key \| openai_compatible \| anthropic_api \| none — credential the harness authenticates with — under claude_sdk: plans only, API only, or plans first with automatic failover to the API (the default) |
| `agent_honesty_model` | Not exported | Defined by the settings declaration |
| `agent_model_context_windows` | Not exported | Defined by the settings declaration |
| `agent_pydantic_ai_tier_models` | Not exported | Defined by the settings declaration |
| `agent_route_order` | `["subscription", "api_key"]` | list — access routes in the order tried: the subscription logins first, then each paid route |
| `agent_skill_models` | Not exported | Defined by the settings declaration |
| `agent_stage_models` | Not exported | Defined by the settings declaration |
| `agent_tier_effort` | Not exported | Defined by the settings declaration |
| `agent_tier_models` | Not exported | Defined by the settings declaration |
| `anthropic_api_key_pass_paths` | Not exported | Defined by the settings declaration |
| `anthropic_oauth_pass_paths` | Not exported | Defined by the settings declaration |
| `cost_model_prices` | Not exported | Defined by the settings declaration |
| `decision_model` | `"no"` | str, one of: no \| assess \| yes — no: the LLM harness decides; assess: it decides and the decision model is also asked, the pair recorded; yes: the decision model decides the owner's replies and messages it is sure of |
| `decision_model_name` | Not exported | Defined by the settings declaration |
| `decision_model_url` | Not exported | Defined by the settings declaration |
| `dream_umbrella_url` | `""` | str — issue whose ticket queues the dream pass's collected gaps for the backlog sweep; blank queues nothing |
| `e2e_repos` | Not exported | Defined by the settings declaration |
| `factory_commit_identity` | `""` | str — the "Name <email>" every commit a factory run makes is authored and committed as, and the one a branch is re-authored to before it ships; blank leaves git's own identity, and a factory boot fills it from the account of the factory's forge token |
| `foreign_branch_push_gate_enabled` | `true` | bool — refuse a push onto a branch another author owns |
| `gate_relaxation_gate_enabled` | `true` | bool — refuse a change that weakens a safety gate without approval |
| `gitlab_events_subscription` | `""` | str — Pub/Sub subscription the inbox loop pulls GitLab webhook events from; empty is off |
| `mcp_every_caller_is_admin` | `false` | bool — treat every signed-in MCP caller the registry does not refuse as an admin |
| `mr_description_first_line_check` | `false` | bool — the first line of a pull request description must match mr_title_regex too |
| `mr_description_sections` | Not exported | Defined by the settings declaration |
| `mr_reminder` | `{"channels": {}, "default_channel": ""}` | Defined by the settings declaration |
| `mr_title_regex` | `"^(feat\|fix\|docs\|style\|refactor\|perf\|test\|build\|ci\|chore\|revert)(\\([^)]+\\))?!?: \\S.*"` | str — regex a pull request title must match |
| `notion_write_allowed_roots` | `[]` | list — Notion ids the integration token may write under; with none, every write is refused |
| `notion_write_denied_roots` | `[]` | list — Notion ids never written under, even below an allowed root |
| `openai_compatible_base_url` | Not exported | Defined by the settings declaration |
| `openai_compatible_credential_entry` | Not exported | Defined by the settings declaration |
| `openai_compatible_extra_headers` | Not exported | Defined by the settings declaration |
| `openai_compatible_lane` | `"factory"` | str — which work lane routes to the OpenAI-compatible endpoint |
| `openai_compatible_model` | Not exported | Defined by the settings declaration |
| `operator_oauth_apps` | Not exported | Defined by the settings declaration |
| `out_of_band_merge_gate_enabled` | `true` | bool — refuse a merge that skipped the recorded review path |
| `overlays` | Not exported | Defined by the settings declaration |
| `owner_voice_file` | `""` | str — the file holding the owner's voice, which every text written in their name follows; empty is none |
| `pin_release_branch_prefixes` | `[]` | list — source-branch prefixes of the pin and release requests another team owns; empty leaves none alone |
| `provision_max_concurrency` | `0` | int — provisioning steps that may run at once |
| `raw_pid_kill_gate_enabled` | `true` | bool — refuse a kill that names a process by a raw pid |
| `renovate_author_logins` | `[]` | list — exact forge logins of the Renovate bot accounts; empty recognises no Renovate merge request |
| `repos` | Not exported | Defined by the settings declaration |
| `review_auto_daily_cap` | `10` | int — distinct automatic colleague reviews per day in the owner's time zone, pristine merge requests in present hours; requests naming the owner are not counted; 0 admits no automatic review |
| `review_skill` | `""` | str — skill a review dispatch runs |
| `review_skill_alternates` | `[]` | list — extra per-PR review skills a review dispatch may load |
| `self_signup_email_domain` | `""` | str — email domain whose accounts register as colleagues on first MCP sign-in; empty, the default, is off |
| `send_proxy_allowlist` | `[]` | list — destinations the send proxy may deliver to |
| `skill_loading_gate_enabled` | `true` | bool — refuse a turn that skipped a skill the loader required |
| `snapshot_baseline_gate_enabled` | `true` | bool — refuse a snapshot diff taken against a stale baseline |
| `standing_start_assigned` | `false` | bool — an admin's standing yes covers every issue whose assignees are all admins: such an issue starts with no start card once its check before asking says to start it |
| `standing_start_label` | `""` | str — issue label an admin's standing yes covers: such an issue starts with no start card; empty asks for every start |
| `tracker_status_label_scope` | `""` | str — scoped-label prefix whose issue label is the tracker status, ahead of the work-item status; empty reads no label |
| `umbrella_issue_labels` | `["epic", "umbrella", "tracking"]` | list — labels marking an issue as an umbrella/epic parent intake never claims |
| `worker_quiescing` | `false` | bool — deploy drain gate — cleared on a fresh init; freeze with `t3 loop preset use off --reason maintenance` |

## Retired declarations

`src/teatree/config/declared_keys.txt` records every retired key as a `RETIRED <key>` line, and `config_setting set` refuses each with its reason.
<!-- END GENERATED: settings-reference -->

The worker's scheduled reclaim sweeps its own `/tmp` and `/var/tmp` and the workspace root outside the ticket checkouts
with a fixed three-day idle window, resuming each root after the last checked entry when a pass runs out of time; the
manual retention command uses the same roots and windows unless given its own. The same pass reclaims abandoned
`t3-verify-gates-*` and `t3-merge-tree-*` directories after three hours, judged by the newest file in each tree, and
keeps any directory a process references by working directory, command line or environment (a zombie holds nothing; a
same-uid process whose working directory or environment is denied is judged by its command line; any other unreadable
reference stops deletion for that pass). The plan reports the file bytes freed or the refusal, and a failed removal is
logged.

### 10.1.2 Agent model tiering and routes

The `agent_*` DB settings hold the model and effort settings for spawned sub-agents.
`config.agent_spawn.resolve_agent_config` reads them through the Django-free cold reader at global scope, so they are
available before settings bootstrap; overlay-scoped `agent_*` rows do not affect it. The tier model, floor and spawn
merge rules are in [agents-and-mailbox.md](agents-and-mailbox.md), and route selection, fallback and holds in
[backends-and-sync.md](backends-and-sync.md#detail-c2b7f0b2eb54). The table shapes:

```toml
[agent.phase_models]              # per-PHASE model tier for the spawned sub-agent (model_tiering)
planning = "frontier"             # pin a phase up; "" / "default" / "inherit" opts out
testing = ""                      # explicit inherit (no --model)

[agent.skill_models]              # per-COMPANION-SKILL model floor (MODEL only, no effort axis)
code-review = "frontier"          # a loaded skill RAISES the spawn model to at least this tier
```

- `agent_tier_effort` overrides the effort of an abstract tier, merged over the shipped `{"frontier": "xhigh",
  "balanced": "xhigh", "cheap": "xhigh"}`. The scale is `low | medium | high | xhigh | max` with no `off`; an off-scale
  value is a `ValueError` at parse and a `t3 doctor` FAIL. `t3 agent` passes no mode, model or effort to the
  interactive session.
- `agent_stage_models` holds each stage's model and harness. It ships planning, debugging, reviewing and architectural
  review at `frontier` (Opus 5.5), coding, the retrospective, testing, shipping and coordinating at `balanced` (Sonnet
  5.5), and requesting review, ticket assessing and the docs refresh at `cheap` (Haiku 5.5). Reviewing, requesting
  review and testing also pin the `claude_sdk` harness. A stored stage overrides only the fields it names, so
  `{"testing": {"harness": "inherit"}}` unpins the harness and keeps the shipped model.
- `agent_skill_models` maps a skill to a model floor that only raises the spawn model (`cost.tier_rank`). On an
  inheriting phase (`coding`, `debugging`) a floor applies only when strictly stronger than `opus`. `t3 doctor` warns on
  a floor naming no known tier.

`agent_skill_models` also accepts an ordered route list per canonical skill name (`code`, `review`; aliases are not
guessed):

```bash
t3 <overlay> config_setting set agent_skill_models \
  '{"code":[
    {"harness":"claude_sdk","model":"sonnet","provider":"subscription_oauth","tier":"frontier","effort":"xhigh"}
  ]}'
```

Each candidate requires `harness` and `model`; `provider`, `tier` and `effort` are optional. `config_setting set` checks
the shape only and names the failing entry (`agent_skill_models['code'][0].model`); an unregistered harness, an invalid
provider, an uncatalogued model or an effort the harness does not support rejects the candidate at dispatch, and the
next one runs. An `agent_stage_models` harness is refused unless it is an `AgentHarness` or an inherit sentinel. An empty
list inherits; a string keeps the floor meaning. The lifecycle skill of the active phase owns routing when it has a
list; otherwise a single owning companion does, an owner another owner `requires` yields to it, and unrelated owners
are an ambiguity dispatch refuses. A phase that bars write tools is routed only by its own lifecycle skill.
`factory_phase_harness_candidates` and a skill-owned route are mutually exclusive for one dispatch. Fallback is limited
to authentication, quota, model access, transport and provider-5xx failures; a guardrail block is terminal, and a task
whose external side effect already started is requeued, not replayed; a parked thread resumes only through the same
harness. Route availability is keyed by overlay, harness, provider, model and phase. A worker caches healthy results
for ten minutes and unavailable results for two. It stores shared holds in `AgentRouteAvailability` and signing-pool
holds in `AgentAccountRouteAvailability`, so a worker on the previous release can still update the shared row during
an upgrade. A typed quota or authentication failure holds its candidate for an hour, a classified
timed limit with a reported reset holds it until that reset, and agent narration alone never holds a route; other
failures hold for two minutes. A routed subscription limit rotates the signing account or parks the task to its reset
without holding the route. Health shows each route held longer than a probe answer (route, phase, reason, retry time)
and, over 24 hours, the failures of each route per phase and cause that repeated (`core/factory/route_health.py`). No model costlier than `frontier` is routed to unless an operator writes its id into these
settings.

### 10.2 Django Settings (framework-level, in teatree's settings.py)

| Setting | Type | Purpose |
|---------|------|---------|
| `FACTORY_CLAUDE_STATUSLINE_STATE_DIR` | str | Directory for Claude Code's per-session statusline state files used by `src/teatree/agents/handover.py` (default: `/tmp/claude-statusline`). Distinct from the loop's rendered statusline file (`FACTORY_STATUSLINE_FILE`). |
| `FACTORY_FACTORY_REFRESH_BUDGET` | int | Seconds the status line's background refresh may run before it is killed (default: `10`); its cache is `${TMPDIR:-/tmp}/t3-factory-figures-<uid>`. Read by `hooks/scripts/statusline_factory.sh` only. |

### 10.2.1 OverlayBase Config Methods (`OverlayConfig`)

Overlay-specific configuration lives on `overlay.config` (an `OverlayConfig` dataclass attribute on `OverlayBase`) and on a few overlay-class properties. Backends auto-configure from these (see § 7).

| Method / property | Return type | Default | Purpose |
|---|---|---|---|
| `code_host` | `str` | `""` | The one forge the overlay works on: `"gitlab"` or `"github"`. Empty reads both, GitLab first, each where its token is stored; any other value raises. With `"github"`, GitLab's token is read only where a route for it is stored |
| `get_gitlab_token()` | `str` | `""` | GitLab PAT |
| `gitlab_url` | `str` | `"https://gitlab.com/api/v4"` | GitLab API base URL (only set for self-hosted) |
| `get_username()` | `str` | `""` | The user's handle on the code host (filters "my PRs") |
| `pr_auto_labels` | `list[str]` | `[]` | Labels to apply when creating PRs |
| `pr_auto_reviewers` | `list[str]` | `[]` | Reviewers set in the create call, the only sanctioned reviewer assignment. Applies only on a repo written under a credential that is not the overlay-wide one (`OverlayConfig.acts_as_distinct_identity_on`), so it never names the author as reviewer. `t3 <overlay> review apply-reviewer-policy` applies it to older PRs the repo's bot identity authored |
| `messaging_backend` | `Literal["slack", "noop"]` | `"noop"` | Selects the `MessagingBackend` |
| `slack_scope_profile` | `Literal["full", "dm_only"]` | `"full"` | Bot reach (§10.1 "Scope profiles") |
| `slack_token_ref` | `str` | `""` | `pass` entry **prefix**; `<ref>-bot` and `<ref>-app` resolve the two tokens |
| `user_token_ref` | `str` | `""` | `pass` entry **full path** of the human's `xoxp-` token; an unresolvable ref is flagged by `t3 doctor` |
| `slack_user_id` | `str` | `""` | The user's Slack ID (filters mentions/DMs) |
| `get_review_broadcast_channels()` | `list[tuple[str, str]]` | `[]` | (channel name, channel ID) of each channel colleagues broadcast review asks in; a review request's own channel is its repository's `ReviewHooks.review_route` |
| `get_transition_emojis()` | `dict[str, str]` | `DEFAULT_TRANSITION_EMOJIS` | Emoji reactions per ticket-state transition |
| `known_variants` | `list[str]` | `[]` | Known tenant identifiers for `detect_variant()` |
| `frontend_repos` | `list[str]` | `[]` | Repos whose changes trigger frontend-flavored CI gates |
| `brand_title` / `brand_logo` | `str` | `""` / `"dash/mark.png"` | Dashboard header name and mark |
| `scanned_overlays` / `close_trailer_banned_namespaces` / `dogfood_smoke_target` | `list[str]` / `list[str]` / `str` | `[]` / `[]` / `""` | Overlays the full-fleet scanners sweep (empty: all), `namespace/repo` patterns whose publishes lose auto-close trailers, and the overlay the dogfood smoke exercises |
| `review_handover` | `dict[str, str]` | `{}` | The channel bot that hands reviews over: `app_id`, `line` and `group` (see backends and sync) |

### 10.3 Logging

`default_logging(namespace)` in `config/loader.py` returns a Django `LOGGING` dict. Its file handler, `DailyLogFile` (`config/log_file.py`), writes `~/.local/share/teatree/<namespace>/logs/teatree-YYYY-MM-DD.log`, one file per UTC day with UTC timestamps. It never renames a file, so processes sharing the directory lose no line, and it keeps the newest 15 days. A day is capped at 128 MiB and past the cap lines are dropped with one marker line per process; a record is cut at 131072 characters (512 KiB in UTF-8, which the file is written in), so a day never exceeds 129 MiB and the retention ceiling is 15 x 129 MiB, under 2 GiB. The file and console handlers log at INFO; the `teatree` logger stays at DEBUG. `t3 <overlay> logs search` reads these files, the admission holds and the overlay's cloud history (`OverlayConfig.get_log_history_source()`).

### 10.6 Outgoing-text detectors

No word list is configured anywhere: names in repository files are held by review. The detectors are code-resident,
carry no operator-private value, and stay committed:

* `teatree.hooks.opaque_id` — the real-shaped Slack/forge ID detector and its synthetic-placeholder allowlist.
* `teatree.hooks.privacy_generic_detectors` — the credential, email, home-path, private-IP and internal-hostname
  regexes, shared by `teatree.hooks.pushed_text` (behind `scripts/privacy_scan.py`) and the forge-write gates. A
  proven-private destination runs only the
  credential one; a public or unproven destination runs all of them, with no allow list.
* the eval-fixture personal-marker / profanity guard — a generic fixture-hygiene check.

### 10.6.1 Every declared setting has an owner, and that is ASSERTED

Ownership is derived from the source, never listed. `quality.loop_setting_ownership` attributes a key to the loop whose
code is its only reader (a key a loop and non-loop code both read belongs to neither, so a declaration moves when a
reader moves), and `quality.setting_readership` asserts that no declared setting is unread; an unread key is activated or
deleted with the owner's decision. The walk covers `hooks/`, `.sh` readers and the resolvers in `config/`; prose is not
readership. An unreadable root refuses rather than answering empty, and a planted-key control proves the walk reads.

### 10.6.2 The owner's voice

`owner_voice_file` names one file holding the owner's voice; empty, the default, is none. `core/publishing/owner_voice.py` is
its only reader (`tests/conformance/test_owner_voice_has_one_reader.py`). A run that writes in the owner's name (their
reply, a merge request's title and description, a review of a colleague's merge request: `writes_in_owner_name`) gets
the file's text at the end of its phase block, and with the file set but unreadable or empty the dispatch is refused
before the harness opens (`owner_voice_refusal` in `pre_harness_refusal`), so no such text is written without it. An
install that cannot reach the owner's folder points the setting at a copy.

### 10.7 Shipped defaults + the unified settings schema

The field and registry declarations own shipped defaults (`UserSettings`, `COLD_SETTINGS` and `COLD_HOOK_SETTINGS`).
After changing a declaration, run `uv run python scripts/hooks/generate_defaults_toml.py --write` to regenerate
`src/teatree/config/defaults.toml`, the statusline defaults and `declared_keys.txt`. The prek hook and CI report drift
with a diff and preserve the author's edits. The resolver reads declarations and each key resolves `env → DB(overlay) → DB(global) → overlay code default → declared default` through
`config.effective_default`. The table has the `config_setting export` / `import` shape (the declaration hierarchy as
nested group sub-tables, `mr_reminder` as its own setting); every reader flattens it back to the flat key namespace. It
carries exactly the `Category.DEFAULT` keys; `Personal` and `Secret` keys are absent by construction.
`tests/config/test_declared_default_base.py` pins each field's type and value, and each shipped cold-hook value equal to
its registered default.

**Seed tables.** The 25 default loops, the 5 curated modes and the 2 weekly schedules ship as data in the same file:
`[loops.<name>]` (cadence, optional `daily_at`, `colleague_facing`, `description`, and `prompt_body` for the one
prompt-backed loop), `[modes.<name>]` (availability and colleague-action allow-list), `[loop_presets]` (one row per loop,
one column per mode; a mode with no column, `off`, runs nothing) and `[schedules.<name>]` with its `[[...slots]]`.
`teatree.loops.seed.DEFAULT_LOOPS` and `preset_seed.default_preset_specs` / `default_schedule_specs` build their specs
from these tables through `config/seed_defaults.py` (stdlib `tomllib`, no pydantic or Django, held by a subprocess
control). The `[loops]` order is the seed order, pinned by `tests/teatree_core/test_initial_migration_seed.py`, and the
file is excluded from `toml-sort`. Seeding is `get_or_create` by name, so an edited seed table changes a fresh install
and never an existing row; `t3 loop preset apply-shipped [<name>…] [--dry-run]` sets a stored mode to the shipped
column, and `t3 doctor check` names the loops a stored mode holds off that it would switch on. Export emits only the
seed fields a live row changed from its seed; import refuses the whole file on an unknown entry, field or wrong-typed
value (see [TOML interchange](#detail-f103416d400d)).

**Snapshotting the live box is a report.** `manage.py snapshot_settings_defaults` proposes the live global-scope
values onto the current file and renders the diff (key, shipped now, proposed, scope) plus a unified diff, and writes
nothing: adopting a value means editing its declaration. The planner re-renders `[teatree]` into the current file text
(`ShippedFile.text`), so every seed table and comment survives, and it declines safety-posture, dark feature-flag and
owner-workflow / engagement keys.

**Declarations.** `config/declaration.py` carries the cold-safe field metadata (value, parser, help, category, storage
form); each `UserSettings` field has one `SettingSpec`, and cold and hook settings keep the same metadata in their
registry entry. `schema.py` builds the `pydantic-settings` view from them; `setting_registries.py` derives the overlay
parser map and the box-global set; `declared_keys.txt` records the declared namespace, and removing a key needs a
`RETIRED` or `RENAMED` entry. `cold_defaults.py` keeps only the flattening primitive for TOML interchange (its
subprocess control in `tests/config/test_cold_defaults.py` pins that it imports neither pydantic nor Django). The
statusline shell reads its two defaults from the generated `statusline defaults` block, and
`tests/teatree_config/test_declared_default_literals.py` fails when a module names a declared key and also holds an
integer of 20 or more equal to its default. A hand-authored `defaults.toml` as a default tier is declined: it would turn
one declaration edit into two and add a second runtime default source. Reopen it only when a measured hook reader needs
a packaged default.

**Import** (`import_toml_to_db(text, dry_run)`, `t3 <overlay> config_setting import`) is the inverse of export; the
round trip, the withhold rules and the private backup are described under
[TOML interchange](#detail-f103416d400d). A backup carrying a renamed or retired key is refused with a migration hint
(for example `orca_router_lane` → `openai_compatible_lane`). A `SAFETY_POSTURE_KEYS` row that would change the store is
refused unless the caller passes `allow_safety_posture` (default False); the CLI passes it, and the dashboard passes it
only with the typed confirm phrase, its dry-run preview flagging each safety-posture row first.

**The settings page** (`/dash/settings/`) is model-driven and editable: it walks the schema, writes each edit through
`ConfigSetting.set_value`, restores a default by deleting the row, and asks for a confirm phrase before a safety-posture
write. A secret value and its shipped default are masked to `***` before the row enters the response context. Layout,
cells, help text and provenance are in the [settings dashboard detail](#detail-f103416d400d). A drifted `<select>`
offers `— restore default —`, and a safety-posture cell's confirm field comes before its value control because
`hx-include="closest td"` reads it when the value changes.

**The import/export page** (`/dash/import-export/`) states the dump's scope before the controls, from
`core/config_interchange/scope.py`'s `EXPORT_SECTIONS` (one entry per top-level table, declared off the constants the
writers use), because a dump also carries the `[loops.*]` / `[modes.*]` / `[schedules.*]` seed families.
`tests/teatree_core/config_interchange/test_scope.py` pins the statement against a real export (`[backup]` is the one
exception). The dry-run preview counts per section (`dash/interchange.py`'s `changed_sections`), and
`/dash/settings/export/` redirects here with its filters. With no term source the browser export answers 503 `Export
refused`, while an import preview proceeds unscanned under a red `Rows were not content-scanned` banner with every value
shown withheld.

**Grouping.** `config.setting_groups.group_tree` is a nested hierarchy (`Gates / Quality / Merge & done`) derived from
each declaration base's `GROUP_PATH` class var in `UserSettings.__mro__` order; a key no base declares is grouped by its
registry. `tests/config/test_settings_group_partition.py` pins the bases disjoint and exhaustive, so a node holds rows
or subsections, never both. The leaves are the dashboard sections, and every key is reachable through exactly one of
them; an unknown group collects in a visible leftovers section. `setting_groups.group_outline` streams the same tree
for the three text surfaces (`config_setting export`, the shipped `defaults.toml` and `config_setting list`), and the
two TOML surfaces render it as nested sub-tables (`[teatree.Gates.Quality."Merge & done"]`) through the one renderer
`setting_groups.grouped_settings_table`. `tests/config/test_defaults_file_grouping.py` pins the shipped key order and
names the group a misplaced key belongs under, and `tests/config/test_defaults_snapshot.py` keeps the committed file a
fixed point of the renderer.

**Readouts.** `/dash/config/` redirects to the settings page. Its readouts that are not `ConfigSetting` rows (the
resolved model and effort pins, each credential's `pass` entry and whether it resolves, and the self-repairs the loop
applied) live in `dash.settings_readouts` above the groups, on their own 15s poll (`/dash/settings/readouts/`). A
row's default comes from `declared_defaults()` and `effective_default()`, not from the generated file; a Secret or
Personal key has no verdict and its default is masked. `tests/teatree_dash/test_static_assets.py` checks the verdict
palette in both themes.

**Seed fields.** `POST /dash/settings/seed/<table>/<name>/<field>/` writes one loop, mode or schedule
seed field through `core.settings.seed_editing`, which delegates validation and persistence to the
config-interchange seed writer. A field owned by a dedicated editor is refused with that editor named, an entry
`defaults.toml` does not ship is refused as unknown, and a shipped entry with no local row is refused as not
present; the endpoint creates no row. A landed write answers 204; a refusal answers a plain-text 400.

**Django admin (`ConfigSettingAdmin`).** The fourth write surface, held to the same two boundaries. A secret value is
masked wherever the admin renders it: the changelist column, the change form (a write-only widget, so submitting nothing
keeps the stored value), the `seed_value` copy, and `ConfigSetting.__str__`, which carries the coordinate alone. Every
write runs `ConfigSetting.objects.set_value`, and `ConfigSetting.clean` runs the same cross-key check, so an
inconsistent coupled pair is a form error. The masking rule is one function, `teatree.config.value_visibility.is_secret`,
in `config` so the Django-free rescue writer can use it. There is no `list_editable`: an inline widget cannot mask, and
the changelist formset bypasses the write seam.

### 10.4 Data Storage

`~/.local/share/teatree/<namespace>/` — namespaced data directories created by `get_data_dir()`.

### 10.5 State Placement Rule — Cache vs Intent

**The DB `ConfigSetting` store is the source of truth for user config *intent*; other DB state is *derived* cache.** Config settings are authored directly in the store (§10.1.1). A NON-config datum may live DB-only **iff it can be deleted and deterministically rebuilt** from the config store plus repo state — deleting a derived row must lose no user intent. If losing a datum would lose user intent, it is config (authored in the store), not derived cache.

Consequences: genuinely bootstrap-readable settings (DB path, log level, `DJANGO_SETTINGS_MODULE`) resolve before the DB store is consulted — they must work with the store absent. User-authored config intent (`review_auto_daily_cap`, the send allowlist) lives in the `ConfigSetting` store. Derived/observational state (cached env values, last-seen branch, lifecycle phase history) is DB-as-cache and carries a regeneration path. The read/round-trip affordance is preserved by `t3 config show` — a read-only view of resolved config — by `t3 <overlay> config_setting set|clear|list`, and by `t3 <overlay> config_setting export`, which dumps the store to a TOML backup.

### 10.8 Deployment values in the environment

What must be known before Django and the control database are open is an environment value of the instance, in
its `factory-config` ConfigMap, never a `ConfigSetting` row: the role (`FACTORY_ROLE`), the deployment mode
(`FACTORY_DEPLOYMENT_MODE`) and the switches the mode fills in. [Deployment modes](deployment.md#deployment-modes)
lists them, with what `personal` and `company` imply. These names carry the `FACTORY_` prefix. While a name with the
retired `TEATREE_` prefix is set, no role starts, and the refusal says the new name (`teatree.setting_prefix`).

## Reference detail

### <a id="detail-fcc8c68bb699"></a>Existing dashboard routes expose the recorded OTel state

**Existing dashboard routes expose the recorded OTel state.** `/dash/live/` and `/dash/health/` (including their polled fragments) share `dash.telemetry.build_telemetry_view`: it reads only the fixed-size local admission, factory and lifecycle JSONL tails, then joins at most twelve observed issue digests to the indexed `SelfImproveFiring.dedup_key_digest`. An issue row names its allowlisted cause, observed age, latest observation and last *recorded* action; a linked repair ticket is offered only when a firing actually has one. A boot-ready observation clears earlier boot failures, and a durable `resolved_at` clears an older runtime observation. The feed is labelled current, stale after ten minutes, or unobserved in the last day; none of these labels alone proves worker health. GET views run no network or subprocess probe, and `/dash/cycle-time/` continues using its existing transition/attempt duration model rather than a second OTel duration store. `/dash/sessions/` and `/dash/skills/` project each persisted `TaskAttempt.result.skill_assurance` receipt into requested, found, injected, explicit-load, optional observed-load and evidence-*skill* names, capped to recent attempts and safe name shapes. They never render evidence bodies. `agent-declared application` means an agent-provided application receipt plus observed Skill-tool or `SKILL.md` reads for explicitly loaded skills, not independently proven application; inline skills still rely on declaration. Missing observed loads or an absent or incomplete receipt reads as unverified, never used.

The worker reads host pressure and adjusts capacity every `ADMISSION_SETTLE_SECONDS`. A smaller decision holds new starts while existing runs finish.

The resident coordinator hands over after a completed turn reaches `RESIDENT_ROLLOVER_FRACTION` (0.8, in
`agents/live_idle.py`) of the serving model's reported context window. It does not apply to colleagues'
coordinators or ticket workers.

`owner_asks_tick_cap` is a positive integer in the `t3-teatree` entry of the `overlays` registry (default `5`). It caps
new obligation and filing workers together in each ledger tick. With `owner_asks_loop_enabled` set to `false`, the cap
applies to filing workers alone. The tick uses the stored cap when valid and the default otherwise. Measured admission
limits apply independently.

A restating worker hands back the references it read in `restated_facts`, and the tick reads each back itself
(`owner_asks.restated_facts`). When the worker found the ask done, the tick delivers it as the `restate` actor on the
first read-back that belongs to the ask and that the delivery check accepts: a merge request of the ask's linked ticket,
or on a ticketless owner ask one the owner named in their own messages on it (by URL or `group/project!iid`), whose state
the tick reads from the forge; for an obligation also a file or a snippet. An obligation then closes on
the same tick; anything else delivers nothing. When the worker moved nothing, its dispatch row
keeps those facts as `unchanged`, and no other restate starts for the ask until one of them, the ask's own record or
its linked ticket and pull requests change: there is no time or count cap. The tick reads a file or snippet only inside
the workspace, and only a regular file of bounded size. A reference that cannot be read is no change and is named among
the tick's unreadable lines, and a row whose facts cannot be received at all is kept as having read nothing.

### <a id="detail-f103416d400d"></a>Credentials, config interchange and the settings dashboard

**Credentials.** The `teatree.utils.secrets` facade resolves one store at first use, `ResolverStore`: it asks the one overlay resolver (`provisioning.secret_store`), so a name the overlay holds is read, written, removed and listed there, and any other name reads as absent while a write or a removal of it raises a `SecretStoreError`. A store installed in code (tests install `MemoryStore`) always wins. The control DB holds no secret value. `t3 <overlay> secrets ls|set|rm|verify|get|exec` act through that store: `set` reads stdin or a hidden prompt and the overlay refuses a name it does not write, naming where it is read from; `verify` prints `ok|absent|unreadable` per referenced name, never a value, and exits 1 only when a name is unreadable; `get` prints one line to a pipe (exit 1 absent, 2 unreadable, 3 on a terminal, which the host launcher also refuses on the host) and `exec` places values in the child's environment only. The secret-print detector denies an unredirected `secrets get`.

**Boot-time credentials.** The routing lists exist only after the first migrate, so the init role runs `t3 <overlay> credentials check` (it prints `ok|absent|unreadable` per entry and exits 1 when none is usable) right after `db migrate` and refuses to converge unless an instance AI credential reads: `CLAUDE_CODE_OAUTH_TOKEN`, `ANTHROPIC_API_KEY`, or any entry listed in `anthropic_oauth_pass_paths` or `anthropic_api_key_pass_paths`, whatever its name. `teatree.credential_inventory.instance_ai_credentials` is the one inventory behind that command, the critical `ai-credential-missing` health signal (the factory reads RED without one) and, through `PassPathSelector.scoped_paths`, the token report; it is memoised for five minutes per process. Work started by a registered non-superuser rides that user's own saved Claude login or API key and never the instance credential (`docs/blueprint/operators.md` § Credential scopes).

**Stranded pre-commit patches.** `prek` / `pre-commit` stash every unstaged change in the checkout before running hooks and restore them afterwards; the restore can FAIL (the tree moved on in between, so `git apply` reports `patch does not apply`) and the working tree is then left holding NONE of those changes — the edits are gone from disk, `git status` reads clean, and the only notice is one line in a hook log. The patch file is written on every commit with unstaged changes and never deleted, so its EXISTENCE is the normal steady state and carries no signal; `checks_stranded_prek_patches` therefore keys on CONTENT — a file-hunk whose EVERY added line is absent from the working-tree copy of that same file — bounded to a 24-hour window, since an abandoned edit and a lost one are indistinguishable once they age. Advisory (never gates the exit code), and it names the patch that still holds the work. The root cause is two lanes committing in ONE checkout, which one checkout per lane removes and nothing inside a shared checkout can. Both this check and the untracked-debris check beside it take their bearing from `cli/doctor/checkout_root.doctor_checkout_root` — the declared invocation cwd's checkout, else the installed clone, never `Path.cwd`, which inside the container is the image's WORKDIR and no checkout at all, so a cwd-anchored check resolves no repository there and reports nothing while returning success. Their tests run from a cwd that is NOT the checkout for the same reason: one that chdirs in first measures a condition the deployed venue never has, and scores a no-op as passing. The debris check reads `status_porcelain_z_strict` so a swallowed `git status` error WARNs UNVERIFIED rather than reading as a clean tree, and `-z` names a path holding a space raw instead of C-quoted.

**Production compose identity.** Host hook visibility, admin forwarding and doctor container probes use the launcher's production project resolver. In-container probes keep the deployed default. Launcher exit 69 remains a named venue fault with the gate's denial posture intact.

**Git-hook install completeness.** `teatree.core.gates.git_hooks_preflight` probes whether a checkout's `pre-commit` and `pre-push` hooks are actually installed — a `.git/hooks` holding only `*.sample` files is a silently-broken install of the same class as the token preflight above: nothing errors, but every push runs with the whole local gate layer absent (the foreign-MR gate and the secret scan). The failure is not that hooks are never installed but that they land in a DIFFERENT clone than the one work happens in: an install into one clone leaves every other checkout of the same repo ungated, so a verdict drawn from the installed clone alone reads green while another clone pushes ungated. `teatree.core.gates.git_checkouts.discover_checkouts` therefore enumerates the checkouts no other mechanism covers — the installed clone, every checkout under the auto-isolated worktrees root (including ad-hoc ones created by a bare `git worktree add`), and the clone owning each — and `probe_checkouts` returns one verdict per git hooks dir, so a worktree family collapses onto its clone. It is Django-free, so setup and doctor can call it before `ensure_django`; a teatree-provisioned worktree already gets its hooks from `worktree provision`. Both the hook installer (`teatree.cli.setup.git_hooks_installer.GitHooksInstaller`, delegating to the existing `teatree.core.prek_hook.install`, which is idempotent by overwrite) and the doctor check `checks_bootstrap._check_git_hooks_installed` consume that one discovery, so the repair and the verification can never disagree; the doctor hard-FAILs per unprotected checkout, naming its path, the missing hook names, the gates each carries, and the remediation. An explicitly set `core.hooksPath` pointing anywhere other than the default hooks dir is the operator's deliberate intent — reported and left untouched, never stomped and never counted as a gap. After `prek validate-config` accepts the selected root config, the installer uses the same explicit hook types for backup and installation. A lookup, validation or parse failure covers every Git hook name in the backup and leaves hook selection to prek. The shared hook config parser supports TOML 1.1 and YAML. A hook prek did NOT write is destroyed by the `prek install -f` this probe triggers, so `teatree.core.hook_quarantine` writes its bytes into `<git-common-dir>/t3-hook-quarantine/` BEFORE that call and REFUSES the call outright when it cannot — durability precedes destruction, and after the park no raise, return or SIGKILL can lose them because nothing is carrying them. What survives is the hook's BYTES, not its DISPATCH: a foreign-config shim dropped at a hook type the root config does not declare is never rewritten, so the operator's `<name>.legacy` beside it stays on disk with nothing left to run it, and only a carried channel — the class this design deletes — could report that. A checkout whose shared git dir `git rev-parse` cannot answer for FAILS the install rather than running `-f` with nowhere to park, which also fails a transient git failure it cannot tell from "not a checkout". What was destroyed is reported by LISTING that directory at one chokepoint (`git_hooks_installer._qualified`, reading `GitHooksProbe.parked` — `quarantined` folded to `None` when the checkout could not be inspected at all — through the single sentence `hook_quarantine.parked_finding`, which the doctor and worktree provisioning emit verbatim so the three surfaces cannot word one finding three ways), never by a value returned out of the install: no line may say `OK` while a hook is parked, on the failing run OR on the re-run it advises, and `_check_git_hooks_installed` FAILs on the same fact for free. A `<name>.legacy` with no `<name>` beside it is parked and NEVER re-activated — measured, prek 0.4.11 deletes it and a resurrected one really does execute on every push, and the filesystem cannot say whether a shim was removed or the operator broke the chain deliberately.

Control-plane Git subprocesses through `teatree.utils.run` pin `core.fsmonitor` off, and pin `core.hooksPath` off for verbs that do not need installed gate hooks or the real setting. `commit`, `merge`, `pull`, and `push` use the checkout's default hooks directory unless a system or global config sets a custom path. A checkout-local or command-line custom path refuses the write, so it cannot silently replace installed gates. An unreadable common directory also refuses the command. Pins follow caller global options and therefore take precedence over a caller `-c` setting. Git still executes hooks planted in the effective hooks directory on these write verbs, including `reference-transaction` and `post-commit`; other executable Git config such as `core.sshCommand`, `credential.helper`, filters and merge drivers remains outside these two pins. Its audit is tracked separately. `config` and `rev-parse` retain the real hooks path for preflight checks. The stdlib-only agent hook probes carry the two off-pins, so a checkout’s ambient Git config cannot run commands during a control-plane probe.

The **DB/TOML partition**: every `UserSettings` field has exactly ONE home, the `ConfigSetting` DB store, with env on top (`SETTING_HOMES` in `config/homes.py`; the TOML carve-out is empty). No `UserSettings` field reads a config file — a value left in `[teatree]` / `[overlays.<name>]` for a DB-home key is ignored on read. The definition registries `REGISTRY_SETTINGS` (`[overlays]`, `[e2e_repos]`, `[repos]`) are DB-home too: one JSON-dict `ConfigSetting` row each (`config/registries.py`), injected into `config.raw` by `loader._inject_db_registries` through the Django-free `cold_reader`, so `discover_overlays` / `load_e2e_repos` are untouched and the factory boots fully DB-configured with no config file present. The nested structured table `mr_reminder` is a JSON-dict row the resolver rebuilds bespoke (`resolution._BESPOKE_STRUCTURED_FIELDS`). The worktree root is fixed in code: ticket worktrees group under `~/workspace/t3-workspaces/<overlay>/` (`config.worktree_root`), and `t3 <overlay> workspace relocate` moves existing teatree-managed worktrees there with `git worktree move` (skipping locked, dirty or live ones; idempotent; `--dry-run`). It is distinct from the CLONE root `config.clone_root` (`~/workspace`, overridable by `T3_WORKSPACE_DIR`), where main repo clones live and which `find_clone_path` scans. A DB-home value is set with `t3 <overlay> config_setting set <key> <json>`; `mr_title_regex` is the Conventional-Commits title pattern the `pr create` gate enforces, with no `--force` bypass.

**The `repos` row declares the instance's repositories** (`config/repos_row.py` reads and checks it; `seam_default/repos.py` `declared_repos()` is the one entry point and derives every view once). Every top-level value is a table keyed by name, the shape the settings export and import carry: `repositories` (name to entry), `trackers` (name to `project_path` and `routes`, label to repository), `review_channels` (name to channel id), `variant_aliases`, and `instance` with `factory_repo`, `engineering_review_channel` and `branch_prefix` (the namespace of the factory's ticket branches, one name component and its slash, read by branch naming and every push rule; unset, it is the deployment mode's, and a row that cannot be read names none, so nothing is cut, renamed or pushed). Each repository has `project_path`, `default_branch`, `owner` (`engineering` or `devops`), `review` (a declared channel name, or `factory`), `enforces_mr_metadata`, and the required [repository actions](operators.md#repository-rights), and may add `forge` (defaults to `gitlab`), `product_workflow` (product merge gates and credential routing), `ci_test_jobs`, `ci_dump_glob` (the committed, already migrated test database a run's `t3 <overlay> run tests` restores before the newer migrations, as a glob under the checkout; the worker writes it into the run's snapshot, since the run has no database), `test_database_env` (for a suite that makes its own test databases: the variable, ending in `_URL`, it reads its server from; the run pod's runner sets it to the pod's own server for everything the run starts, and `run tests` restores nothing before it, `ticket_database/suite_server.py`), `protected_ci_files` (CI files subject to the push rules; an empty list names no protected CI file, so neither the push rule nor the writer-rules probe judges its CI definition, through `forge_writer/rules/ruled.py::declares_no_ci_files`), `owner_merge` (in the owner-merge loop's scope), `merge_train` (left out of that scope for its merge train), `mandatory_e2e` (the end-to-end gate applies), `merge_rules` (the typed rules the factory's own merge must meet, each a table naming its `kind`: `channel_not_in` with `channels`, `target_is_default_branch`, `approval_count` with `minimum`, `label_present` with `labels`, `e2e_receipt_required`, `no_unanswered_bot_discussion` with `bots`, `title_matches_for_paths` with `paths` and a `title` pattern, and `ticket_state`; `merge_gates/merge_rules.py` judges them in order, the default when the key is absent is the channel, target and ticket rules, and a list it cannot apply holds the merge) and `closed` with `closed_exempt_issues` (no write from the factory there, bar the listed issues; `config/closed_projects.py`). An invalid entry is refused on write with its name. The privileged git reads the same row by running `python -m teatree.config.repos_row` with the container's own settings; while the row cannot be read, no repository gets permission.

Forge writes read the repository policy live whenever a control database is configured. Deployed roles require that
database, and a confirmed empty row is valid. The closed-project policy applies to the destination confirmed by the
forge, including named and numeric GitLab projects and GitHub repositories such as `owner/.github`. GitHub review
thread writes read the repository from the thread bound in the mutation. GitHub comment edits and deletes on exempt
issues verify the issue URL against the GitHub API origin and the normalized repository key. Fast push reports a
landed push with the reason for an explicit merge request refusal. An unreadable writer acknowledgment leaves the
merge request outcome unconfirmed. Sentry confirms the requested issue ID and the linked pull request on its
configured forge. Resolution requires a live merge timestamp after the latest regression.

**Pre-Django readers keep a Django-free seam.** The gate kill-switch reader `teatree_gate._gate_key_is_enabled` is DB-first via `cold_reader`.

**Cold reads.** `teatree.config.cold_reader` is a Django-free reader of the `teatree_config_setting` store for the cold bash/statusline/hook path that cannot afford a Django import. It opens one read-only PostgreSQL connection to the URL `FACTORY_CONTROL_DB_URL` names (`cold_db.read_readonly`); with no URL the process has no control DB and every read answers the caller's default, and `read_setting_confirmed` reports a read that could not run as unreadable instead of absent. Every read fails open to the caller's default through `cold_db.fetch_one` (the Django-free PostgreSQL plumbing — URL resolution, read-only session, single-row fetch, `row_exists` — lives in `teatree.config.cold_db`, re-exported through `cold_reader`). Its cold callers are the `teatree_settings` gate readers AND the fast Stop/PreToolUse hooks, so no hook pays a per-call `t3` subprocess that cold-boots Django on the synchronous hot path. A mode is a per-loop on/off table, so no hook asks the control DB what it MEANS. No factory hook runs on `UserPromptSubmit`, so a prompt never waits on the factory or Django: the live turn and the owner's words are read from the session transcript, per-turn state resets at `Stop` (or at the first tool call after a newer owner prompt, since an interrupted turn fires no `Stop`), the question and Slack-DM backlogs are read on demand, and the cold-tier memory recall and the standing directives now due ride the first tool call after the owner's prompt, written by `hooks/scripts/owner_turn_context.py`, a Django-free `PostToolUse` process bounded at 0.3 s that serves each owner prompt once.

**Cold-hook settings.** `teatree.config.registries.COLD_HOOK_SETTINGS` registers the pre-Django, hook-only global `[teatree]` keys that have no `UserSettings` field — the `teatree_settings` gate kill-switches (`out_of_band_merge_gate_enabled`, `foreign_branch_push_gate_enabled`, `raw_pid_kill_gate_enabled`). `import_toml_to_db` unions it with `OVERLAY_OVERRIDABLE_SETTINGS` for the GLOBAL `[teatree]` table only, so a non-default gate or threshold survives the TOML→DB import instead of resetting to its in-code default. `config_setting` get/set/clear handle these keys as part of the unified known-key set (each is folded into `ALL_KNOWN_CONFIG_SETTINGS` by its parser). The cold readers are DB-only: `hooks/scripts/teatree_settings` resolves each flag from the `ConfigSetting` store via `cold_reader` and falls back to the compiled-in `ColdHookSetting.default` when no row exists, so the never-lockout fallback reads no file. A no-silent-drop fitness test mechanically enumerates the live cold-read sites, so a new hook gate flag added without a registry entry turns the suite red.

**TOML interchange.** `teatree.core.config_interchange.migration.export_db_to_toml` is the precise inverse of `import_toml_to_db`: it serialises the `ConfigSetting` store to TOML — GLOBAL rows under `[teatree]`, each overlay scope under `[overlays.<name>]`, each JSON-stored value rendered as its native TOML scalar, every table/scope key-sorted so the dump is a deterministic function of the store's CONTENT — so `export → import → export` is a fixed point. The load side is `import_toml_to_db(text, dry_run)` + `t3 <overlay> config_setting import [--input <path>] [--dry-run]`: it REJECTS unknown and secret/personal-identifier keys (reusing the export withhold rule and refusing the WHOLE import so a bad key never leaves a partial store), validates every value through the same registry parser the resolver applies on read (`ALL_KNOWN_CONFIG_SETTINGS`), and writes NO row for a value equal to the shipped default — so a dump of `defaults.toml` imports to zero rows and `restore = delete row` holds. `t3 <overlay> config_setting export` dumps to stdout by default; `t3 <overlay> config_setting export --help` lists its options. Only `ConfigSetting` rows are read, so bootstrap-file-only and secret-ref keys never materialise in the dump.

**`defaults.toml` round trip and nested file shape.** The store holds only DELTAS from the shipped floor, so two INDEPENDENT filters make the dump the inverse of `defaults.toml`: `default_keys_only` restricts what is ELIGIBLE to the `Category.DEFAULT` key set (dropping registries, secrets, personal identifiers and every overlay scope) and `include_defaults` widens WHICH eligible keys are emitted from divergent-only to all of them, filling a key with no DB row from `teatree.config.provenance.resolve_settings` restricted to the PERSISTED tiers (`env` and the active overlay's code defaults are machine/overlay state a shipped file must not bake in). Both default off, so an unfiltered dump emits exactly the stored rows; both on is the defaults shape, whose emitted key set is asserted EQUAL to the `Category.DEFAULT` set (equality, not a subset — a subset check still lets a key vanish) and which renders through `defaults_snapshot.render_toml`, the SAME emitter the owner-approved `snapshot_settings_defaults` writes with. `export(defaults-shape)` after `import(defaults.toml)` therefore reproduces the file byte for byte, header and seed tables included, on a box that ran the install seed and nothing else (`tests/teatree_core/test_config_export_filters.py` asserts it against the committed file). With `include_defaults` the seed tables are the shipped file's own, each shipped loop, mode and schedule set to what its live row holds (`seed_tables.apply_live_rows`) and `[loop_presets]` carrying each mode's `entries`, so a retuned cadence, loop state or colleague action is in the file; `include_defaults` alone is that file with the overlay scopes and registries added. A live row the file does not ship is reported as not shipped. A schedule's slots, a loop's `prompt_body` and its `replaces_*` fields are shipped-only (`SHIPPED_ONLY_FIELDS`): the file states them and no export or import moves them. Import reads `[loop_presets]` onto each mode's `entries` (the matrix wins over a `[modes.<name>.entries]` table, and a loop neither names keeps its state), so `export → import → export` is the identity for every shape, on the same box and on one that lost the tuning. An ordinary import never removes a value. The file renders the declaration hierarchy as real NESTED TOML tables while the KEY NAMESPACE stays flat — that namespace is the persisted contract every env override, `ConfigSetting` row and cold read depends on — and `config/cold_defaults.flatten_settings_table`, the single Django-free reader, flattens the group wrappers back on read (a sub-table named after a declared setting, `mr_reminder`, is that setting's value; any other is a group). Import applies the same flattening, so a nested file and a flat one resolve identically. The seed-table half of both directions lives in `teatree.core.config_interchange.seed_tables`.

**Export-leak guard.** Secrets MAY live in the DB: the store is private to the operator, so the leak surface is the **export**, not the storage. `export_db_to_toml` applies a **secret guard** (`core.config_interchange.secret_guard.redaction_reason`) that withholds by DEFAULT a known-private key (`teatree.config.secret_settings.SECRET_SETTINGS`: `operator_oauth_apps`, the token refs), a credential coordinate, a personal identifier, and an extra-headers map naming a header off its allowlist — at every depth of a value. `export_db_to_toml` returns a `ConfigExport(toml, redacted)` carrying the withheld `RedactedRow(scope, key, reason)` set; `t3 <overlay> config_setting export` warns each withheld row + a summary on stderr, and `--include-private` selects a personal backup that carries them. Every report names the row and class, never the value.

**A private backup is restorable, and says so.** `--include-private` emits exactly the rows the import refuses, so such a dump stamps itself with a reserved `[backup] include_private = true` table (`stamp_private_backup` / `is_private_backup`, in `config_interchange.secret_guard`), the export names on stderr what it wrote and how to restore it, and `t3 <overlay> config_setting import --restore-private` accepts the private rows of THAT file only — `restore_private` grants nothing unless the document also declares itself a backup, so an ordinary shared dump's secret rows are refused under the flag exactly as without it, and every other caller (the dashboard included, which points at the CLI instead) keeps the default-False posture. The marker is an intent declaration, not a security boundary; what the guard rests on is the DEFAULT import refusing every private row whatever the file claims. Only the SHARED defaults shape stays byte-identical to `defaults.toml`; every private export, defaults shape included, carries the restore marker, and an unshipped loop, preset or schedule is omitted (reported as not shipped, by name only where a term scan clears the name) so the backup restores with `--restore-private`.

**A key whose reader resolves no overlay declares itself box-global.** `SettingMeta` carries a `box_global` marker beside its category and registry; `config.setting_registries.BOX_GLOBAL_SETTINGS` collects the per-setting declarations marked `box_global=True`. It names the loop-timer keys whose scanner is built with `overlay=""` or whose reader is `cadence_seconds()` — a loop timer is one clock per box, so a per-overlay row is either unreachable or decided by whichever overlay the process happens to be. It narrows the SCOPE only: the key stays a DB-home `UserSettings` field and a GLOBAL row resolves through the ordinary chain. The refusal is at the WRITE seam (`ConfigSetting.objects.set_value` / `set_values`, via `reject_unhonourable_overlay_scope`), which is the only way such a row comes to exist, so the resolver never has to decide what an unhonourable row means. A cadence read through `scanner_factories`' per-overlay fan-out (the architectural-review and main-clone-pull cadences) IS honourable per overlay and stays scoped.

**Config writes are bounded, audited and refused to review sessions.** A setting may declare `Bounds` (`config/declaration.py`: `minimum`, optional `maximum`, `zero_disables`, a `why`); `config.write_validation.validate_config_bounds` runs at every write seam — the `config_setting set` CLI, the `ConfigSetting` manager's `set` / `set_values` / `seed`, and the cold writer — so an out-of-range value is refused where the operator sees it, and the doctor config-drift check WARNs on a stored row outside its bounds. Every `set`, `seed` and `clear` appends a `ConfigSettingChange` row (`teatree_config_setting_change`) in the same transaction, with secret and unlisted-header values masked through `config.value_visibility`; a cold-writer rescue write appends the same row when the table exists and says so on stderr when it does not. `config_setting set` / `clear` print the previous value from it, `t3 <overlay> notify digest` lists the window's setting changes, and the doctor drift line names the writer. A review or critic session may not write the live control DB: `T3_CONFIG_WRITE_PHASE` (the task phase) is exported into every dispatched agent's environment, and `config.write_authority.review_write_refusal` refuses a write to the live control DB at the `ConfigSetting` manager and the cold writer when that phase is a review phase; a scratch database is unaffected.

**The settings dashboard renders one section per request, and names value PROVENANCE.** Sections sit on the LEFT and the selected section's rows on the RIGHT: `dash.settings_editor.build_settings_sections` derives the nav from the group tree over the key NAMES (no value resolution), `build_settings_group` resolves one section's rows, and the nav `hx-get`s `dash:settings_group` into the detail pane. The per-row `hx-target="closest tr"` swap is unchanged (an edit never re-renders the document), `key` moved into the `hx-post` URL instead of hidden fields, and the body's `hx-headers` carries ONE CSRF token per page. The partition is total, so every schema key is reachable through exactly one section, asserted over the whole section list rather than within one page. Each cell's tooltip names the tier that supplied its value, from `teatree.config.provenance`, which walks the resolver's OWN layer readers (`read_setting_layers` / `env_setting_overrides` / `overlay_code_defaults`) instead of folding them, so a row's value and the tier that supplied it — env / DB overlay scope / DB global scope / overlay code default / code default — can never disagree; its `persisted_only` mode restricts the walk to the tiers a file can express. Import is a file upload rather than a textarea; the dry-run preview and the safety-posture confirm phrase are unchanged, and both live on the `/dash/import-export/` page rather than here.

**The settings dashboard is a comparison GRID, and its help text is authored once.** A row is one SETTING with its shipped default and one cell, so a value that diverges from the default is one line rather than a hunt. A cell is green while it equals the default and brown once someone has changed it, with the icon and words kept beside the colour so the verdict survives greyscale; each section in the nav carries a brown count of the settings in it that DIFFER. Provenance is the cell's tooltip and there is no *restore default* button — with click-to-edit, emptying a cell IS the restore (`settings_restore` remains as a route for the same delete), and the cell posts itself on change with no save button, swapping the whole `<tr>` back; a refused write answers 400 carrying the row re-read plus its reason. Anything the schema constrains to a listable set (`bool`, an enum, a `Literal`) renders as a SELECT derived from the field's own annotation (`schema.setting_choices`), so an invalid value is impossible to ENTER rather than rejected afterwards. Help text lives once in `config/setting_help.py` — Django- and pydantic-free, because the shipped file is written from the cold path — and renders both as the tooltip here and as the tail of the trailing comment beside that key in `config/defaults.toml`, with the byte-identical round trip still green and `tests/config/test_setting_help.py` pinning the table TOTAL over the schema. That comment LEADS with what the key ACCEPTS — `config/setting_annotation.py` names the stored type off the field annotation and pairs it with the alternatives from the SAME `schema.setting_choices` the select above is built from, written out as one line there and nowhere else — so a dump reviewed away from this page answers "may this take any string?" without the reader opening the schema, and the two surfaces cannot come to disagree about what a key admits. The type naming sits beside the rendering rather than in `schema` for the reason `setting_choices` gives about its own values: how a stored form READS is a surface decision (a `dict` is a `table` in the file), and `tests/teatree_config/test_setting_annotation.py` pins it TOTAL over the schema so a shape it cannot name never ships silently. The page's query cost is one settings read and constant in the number of settings; `tests/teatree_dash/views/test_settings.py` pins it with `assertNumQueries` as an equality between the smallest and the largest section.

**Every dashboard read is bounded by the page, never by table size.** Code that reads a whole table slows silently as the table grows, so four reads are bounded at the source. The cycle-to-date spend chip aggregates in SQL (`TaskAttemptQuerySet.usage_groups` groups on `(model, lane, phase, estimated, reported?)`, `CostBreakdown.from_groups` totals the buckets, and `from_usages` funnels through the SAME accumulator so the per-row and aggregate spellings cannot compute different numbers) behind the `taskattempt_cost_cover` covering index, so the scan reads an index rather than a table whose rows carry the error/result payloads. The drawer keeps the newest `TRANSITION_ROWS` / `TASK_ROWS` / `ATTEMPT_ROWS` of each history — the attempt cap a SQL window, since a prefetch that fetches thousands to render ten is the same unbounded read one level down — and each panel STATES the total it truncated from, because a silent truncation is the same defect wearing a different hat. `build_ticket_lifecycle_mermaid` draws DISTINCT edges: a state diagram is a set. And a polled panel carries `hx-sync` while a board card carries a stable `id`, so a slow render cannot start a second poll over itself or re-morph the element under the cursor. `RequestScopedReadCacheMiddleware` + `teatree.request_cache` collapse the repeated settings / overlay-discovery / preset / loop reads one render issues into one each, memoized only inside an explicitly entered scope (the CLI and the loop tick are untouched) and dropped by ANY non-SELECT statement — keying invalidation on the SQL rather than on model signals is what keeps read-your-writes true for a bulk `update`. Django 6.1's `QuerySet.fetch_mode` with `FETCH_PEERS` batches lazy relation loads, and a manager can apply it per model, but every dashboard page already renders with zero lazy loads (verified under `FETCH_RAISE`), so the explicit tools do the work and `FETCH_PEERS` is applied only where a measured N+1 exists. The 5s-polled outcomes tail takes the newest `LIVE_OUTCOME_ROWS` finished attempts through the partial index `taskattempt_recent_ended` on `(-ended_at, -id)`, a `SEARCH` with no sort, and `build_recent_activity` reads the same way. Every page's plan is pinned by `assertNumQueries` at two populated sizes, so an absolute count AND its flatness both turn red; the index is pinned by its query PLAN instead, since a count cannot see a sort.

**Cycle time is measured continuously, not by hand.** `core/cycle_time/` answers it from recorded rows: `pull_request_flow.py` measures the earliest current admission stamp to merge and open pull request age in seconds, filters merges to the selected window, and feeds the factory signal and the pull request band on `/dash/cycle-time/`; `spans.py` walks each ticket's `TicketTransition` chain over `state_edges` and measures every `from_state -> to_state` edge against its predecessor's timestamp; `timeline.py` splits each span into the stretch an agent HELD the phase and the remainder it merely waited, since a phase starved of dispatches and a phase an agent ground on for an hour are different problems; `distribution.py` holds the percentile the pull request band reports. **The cycle-time work split never subtracts `TaskAttempt.started_at`.** That column is `auto_now_add`, and every attempt row is INSERTED at agent completion, so `ended_at - started_at` is ~0 for every row the factory has ever written — a work-time built on it reports that no agent ever worked. The per-attempt figure on the live, ticket and sessions pages times from `Task.admitted_at` through `TaskAttempt.display_started_at`, never before the same task's previous attempt ended, falls back to the task's claim where it has no admission stamp (`task_attempt.work_started_at`, so the sessions, live and ticket pages then show claim-to-end), and keeps the insert-to-end figure only where neither can be measured (no stamp, or one written after the attempt ended). Work time comes from `Task.admitted_at` (the runner-handoff stamp) paired with the attempt's completion stamp, merged across overlapping tasks so parallel dispatches into one phase are one elapsed stretch rather than double-counted; the span split added no new column, because those figures were already recorded for another purpose. The pull request clock uses the existing `Task.admitted_at` stamp, falling back to the first ticket transition and then the pull request creation stamp when no admitted task remains. `admitted_at` is stamped going forward only, so a span where an attempt demonstrably ENDED yet no task carries the stamp reports its split as UNMEASURED rather than as zero work — calling an unmeasurable stretch "queue wait" would be the same fiction reached by a different route, and it is the shape most historical rows have. `/dash/cycle-time/` (nav item *Cycle time*) shows where the time of the last 10 merged pull requests went and the pull request band; the ticket drawer carries each ticket's transition history and scorecard. Its query plan is pinned flat like every other page.

**A merge's elapsed time is attributed to one cause per minute.** From the earliest recorded task admission to the first merge transition, `core/cycle_time/waits.py` unions agent engagements, then assigns the remaining time in precedence order to a pending human answer, a sibling task holding the checkout, a checkout fence refusal, a quota park, a task waiting for its eventual admission, a still-pending task not admitted for an unrecorded cause, review, or the no-next-task remainder that makes the parts sum to elapsed time. The longest wait is the longest uninterrupted block, with its start and duration, rather than the largest aggregate cause. An unbilled park is not agent work; a billed park is a real run. Work ends at the last real attempt, or at the first park when no real attempt follows admission; a cancel row never leaves work open-ended. A park wait ends at the task’s recorded terminal attempt, so a cancelled, failed or completed task cannot claim the remaining time through merge. A terminal task with park history but no recorded terminal attempt makes the split unmeasured. A terminal task without admission claims no not-admitted wait. Readmission overwrites `Task.admitted_at`, so a ticket whose earlier run is visible but whose first admission is lost reports UNMEASURED rather than a precise split. The checkout park result carries the complete holder identity; a holder on the same ticket marks a sibling wait, and the read model never parses a reason string. An owner checkout-attestation question remains a fence wait. The last 10 merges appear on Cycle time and a summary appears on the Board. Park rows are retained for seven days, so older histories are marked incomplete rather than presented as precise. The headline intervention figure counts recorded hand cancellations between the earliest surviving admission and merge even when the time split is unmeasured; a cancel before that admission is excluded. Hand-created root tasks on each ticket's first session, excluding its first planning task, are shown separately as an inference that may include false positives; other unrecorded actions keep the recorded count a lower bound.

### <a id="detail-9ca1728e22da"></a>The dashboard renders one component per object

**The dashboard renders one component per object.** A `/dash/` page is sections of components drawn with the ac-ui tags (the `ac_ui` package: daisyUI 5 prebuilt, Django template tags, one JS module). Each object (loop, ticket, attempt, session, finding, preset, setting, skill, MR, admin card, mode) has ONE template in `dash/templates/dash/components/`, composed of ac-ui tags and named with its view models, its home page and the variants only that home draws in full in `teatree.dash.components.COMPONENTS`; a compact variant is the `variant` parameter, never a second template. `base.html` is the shell (`ac_ui_head` with htmx and idiomorph, `ac_app_shell`), htmx swap bodies live in `dash/sections/` and compose components only. A badge always carries a word: ac-ui refuses an empty one, and its tone helper is the one place a status word becomes a tone; a lifecycle group's hue comes from `selectors.group_hue`. A table is a table above 40rem and a stack of labelled cards below it. The theme is Django admin's `theme` key, shared with `/admin/`; `dash/css/brand.css` sets the colours and the fonts, and `dash/css/layout.css` says where things sit.

Three checks hold it. `tests/teatree_dash/test_one_component_per_object.py` lexes every dash template and fails when a template outside an object's component reads that object's own fields, when a second template declares its `data-object`, or when a template writes markup an ac-ui tag owns (`ac_ui.testing.raw_component_markup`). The `ac-ui-check` prek hook, ac-ui's own and pinned to the same commit as the package, runs over the dashboard and the admin skin: it blocks a colour literal outside `brand.css` and any rule re-styling one of ac-ui's component classes, and lists elements marked `data-ui-local` as candidates for ac-ui. The `dash-e2e` job runs `e2e/dash` in headless Chromium when `src/teatree/dash/` or `e2e/dash/` change; `test_layout.py` audits every page at 375x812 and 1440x900 against `seed_layout`'s longest labels (a 200-character title, a 120-character branch, an 80-character unbroken identifier) and fails on sideways page scroll, an element wider than its own box and text drawn over text. Wide content scrolls inside a `[data-scroll]` container, and a deliberate truncation carries its full text in `title`.

### <a id="detail-9a719b933c0d"></a>The dashboard answers "what is running right now"

**Agent transcripts have a home in the nav.** `/dash/sessions/` (nav item *Sessions*) lists the most recent `SESSION_ROWS` agent sessions — one row per session, de-duplicated by a SQL window over `agent_session_id` — each linking to its redacted tail at `/dash/transcript/<session_id>/`, whose nav lands back on it. The index renders dispatch facts only and never an attempt's `error` body; the tail routes every line through `redact_for_local_display`, pinned by a Django-test-client test asserting a configured redact term never appears in either page's response bytes. Each row also carries the skill bundle its dispatch recorded, on the shared `dash/components/skill_row.html` rule.

An unreadable checkout volume opens a Health finding. The pressure monitor retries the owner alert while the finding persists, records successful delivery once per incident, and clears both records when the volume can be measured again. The alert omits the checkout path.

**The dashboard answers "what is running right now".** The board renders ticket FSM state, a lagging view: a refused loop and a loop that found nothing both leave it unchanged. `/dash/live/` (nav item *Live*, read model `dash.live.build_live_view`) shows three panels over state that is ALREADY recorded rather than re-derived at render time, under a one-line count of unresolved incidents that links to Health (the incident table lives on Health only): **running** — the tasks whose run holds a live claim (`Task.objects.active_claims()`, the one answer to "what is running" that the doctor's activity check also reads), with phase and elapsed time since the run began, and the lane, model, bundle and transcript link of the latest attempt started during the current claim, when one has been recorded; **queue** — the PENDING/CLAIMED `Task` counts in ONE grouped read (two `count` calls would report an instant that never existed) plus what is next; and **outcomes** — a short tail of ENDED attempts with usage-window parks marked, so a park storm is visible while it happens. Loops have one home, the loop component on `/dash/loops/` (`dash.loop_control.build_loop_rows`): each row states the tick's OWN refusal reason, because `loops.loop_table.loop_block_reasons` is the read-only projection of the same `_admission_block` the fan-out gates on, and a starved flag for an admitted loop no timer drives; the fleet verdict is one line of its Mode section, and Health shows loops only as a finding (a failed read or a dead worker). Polled with the board's `hx-sync` + `morph:innerHTML` pair and pinned by `assertNumQueries` at two populations like every other page. It renders dispatch facts ONLY and never an attempt's `error` body — the transcript click-through remains the one surface showing agent output — pinned by a test asserting a configured secret never reaches the response bytes. Every surface listing a task also renders the skill bundle the dispatch RECORDED (`TaskAttempt.skills_loaded`), through one shared rule (`dash.skills.skill_bundle` + `dash/components/skill_row.html`): the bundle is assembled from sources that can each silently contribute nothing — phase frontmatter, cwd detection, the transitive `requires:` chain against a cached index, the overlay's companions — so an EMPTY bundle on a headless dispatch renders as a fault chip rather than as blank, while an interactive attempt (which resolves no bundle by construction) is exempt. Re-derivation at render time is deliberately not done: it would report today's answer for yesterday's dispatch, the exact bug class the panel exists to expose. A ticket's PR chips render the row's human state label and carry that state as a class, so a merged, a review-waiting and an abandoned PR do not read as three identical chips; `PullRequest.State` has a terminal `CLOSED` member, and the teardown gate, which re-reads every non-terminal row's live forge state, records that verdict (`PullRequest.objects.settle_forge_state`, terminal verdicts only, never on the fail-open `UNKNOWN`), so an abandoned PR stops advertising live work and a settled row is not re-probed on every later pass.

**The default board answers who acts next on each open PR.** `/dash/board/` polls a PR-centric read model every four seconds. Each successful tick records a verified, per-source open-PR snapshot: `PrSweepScanner` covers watched follow-up repositories and `MyPrsScanner` covers the owner’s PRs across its allowed hosts; incomplete reads preserve the prior entries while marking freshness unknown. The board and the tick show only the instance's own PRs, decided once by `core.review.pr_inventory.own_work`: a PR one of its identities authored (`owned`) or one an author ticket records; a colleague's PR, one the factory only reviews included, stays in the snapshot for the hide rule below and gets no card or listing. The board joins those observations with `PullRequest`, `ReviewRequestPost`, pending owner questions, and task/attempt rows, then groups cards by next actor and action. Each group counts every PR and renders one page of 10 cards, paged on its own parameter (`page_<group>`, `BOARD_PAGE_SIZE`), which the poll keeps; the per-card review schedule and last attempt result are read only for the shown cards. CI, approvals, threads, age, review re-asks, and factory activity show their recorded values or an explicit unknown. CI, approvals and threads come from the observing tick alone: `PrSweepScanner` takes the review decision from the forge listing; its listings leave approval and thread counts unknown. `MyPrsScanner` reads approvals as count of required where the host reports them, and unresolved threads, from the host for green PRs. Unknown or stale freshness blocks a merge-ready claim. A verified sweep hides an absent recorded PR only when that sweep watched its repository. The board's next-action decision and the tick's stall recognition live together in `core.review.pr_next_action`. Each `loops_tick` report (human and `open_prs` JSON) lists every own PR its scanners observed with age and next task, PRs with lifecycle rows first, then oldest first, and `loop.pr_stall` acts on each PR stalled on a cause the factory repairs by debugging (red CI, a conflict, requested changes; a draft park or a sweep fault is a blocker, never a stall) (`stall_repairs` JSON, `STALL` lines): each repair starts through `own_mr_fix_rounds.start_fix_round`, the gate the scanner's fix dispatch shares, so a head-scoped `RedMrFixAttempt` claim permits at most one `debugging` task per PR, head, and repair kind, none starts while an older open PR may overlap it, and none past the early states needs a plan decision (an unplanned early ticket is planned first); none starts while any task of the ticket is in flight, and an unknown head, a mint the ticket refuses or review-findings rounds stopped at their bound record an internal `DeferredQuestion` once per PR and cause naming why no repair is safe, without stopping the repair of the other PRs. A PR no author ticket owns is listed and never acted on. FSM-derived phase eligibility controls both the card and drawer buttons, and the task-action POST enforces the same rule. The ticket lifecycle board remains at `/dash/board/lifecycle/`, with every column counted in the database and paged independently at 10 cards (`page_<state>`, `BOARD_PAGE_SIZE`), and its backlog and delivered columns collapsed initially; its in-column dwell is shown only to the minute. The column row scrolls sideways inside a viewport-high container with sticky column headings and per-group scroll snap; the arrow buttons above it and the Left/Right keys move one column at a time. A card whose latest attempt was cancelled or superseded shows that reason as a neutral note, never as an error. An author ticket whose recorded merge request is still open is drawn under PR opened, and its card names the state its FSM is really in. A card whose ticket the forge has not definitely answered for in two hours (`teatree.core.forge_read`: every janitor read stamps the tickets it got a verdict for, an unknown read stamps nothing; a card lifted by its open merge request counts only a read of that merge request, never a fresher answer about its issue) carries a "forge not re-read" chip, so a kept state is never shown as a confirmed one; the next janitor run reads it again.

**The shipped posture is autonomous by default, and every raise is a named authorization.** `config/defaults.toml` is the rendered EXPORT of the declarations, not a tier the resolver reads (`resolution.effective_default` answers from the declaration itself), so a dataclass-default edit and the shipped file move together or not at all. The factory ships end to end with no posture settings: the directive loop is available, with `issue_implementer` and `triage_assessor` admitted by the shipped preset, so a fresh install intakes and delivers without an operator opt-in. A safety-posture key shipped above its fail-closed value is visible in exactly one place: `tests/config/test_defaults_file.py::TestSafetyAndDarkFlagsPinned` carries `_FAIL_CLOSED` (what safe MEANS per safety-posture key) beside `_PINNED` (what ships), and refuses any key whose shipped literal leaves its fail-closed value without an `_OWNER_RAISED` entry naming the authorization. `_PINNED` covers `SAFETY_POSTURE_KEYS | dark_flags` exactly, and every dark flag's literal must equal its own `off_value`. Colleague egress is decided by the active preset's `allowed_actions`, which no setting reaches: "carry the work end to end" is a different decision from speaking to a colleague under the owner's own identity with no per-action approval. The shipped `present` preset allows every action (`["*"]`); `afk` allows the listed bot-only actions, `maintenance` the follow-up and shipping of our own merge requests (`colleague_actions.OWN_MR_ACTIONS`), and `token-outage` and `off` none. Whether a list lets an action out is one rule, `colleague_actions.listed_allows`, asked by a mode and by the instance's `FACTORY_PERSONAL_ACTIONS` ceiling alike, so holding one action holds it. A merge needs a recorded human approver for substrate; the owner's standing order to auto-merge substrate is a recorded `OwnerGrant` naming `substrate_auto_merge`. Every always-on floor (independent cold review, CI-green-before-merge, the leak gate, the recorded-approver keystone) stays, and always-gated destructive operations (force-push to default branches, history rewrites on shared defaults, destructive DB operations on non-ticket schemas, unauthorized external writes) stay gated. Push, PR create and branch pruning run without prompts.

**Setting taxonomy.** `teatree.config.setting_taxonomy` classifies every live config key as a `feature-flag`, `gate`, `gate-switch`, `safety-posture`, `cold`, `registry`, or computed `plain` key. It reads the registries that own those classes and `ALL_KNOWN_CONFIG_SETTINGS`; a key can hold several classes at once. `tests/config/test_setting_taxonomy.py` pins each class to its registry, and `governance_trailer` renders the result beside `config_setting set`/`get` values.

**Feature flags vs. settings.** A *setting* is a durable knob the operator tunes and keeps; a *feature flag* is a TEMPORARY switch that gates in-flight code and is meant to DIE — born with the code it guards, removed once that code is trusted (or abandoned). A future flag uses a `UserSettings` bool or typed-mode field and resolve their VALUE identically through the untouched `env → ConfigSetting(overlay) → ConfigSetting(global) → dataclass-default` chain; the code-level registry `teatree.config.feature_flags.FEATURE_FLAGS` only DISCRIMINATES a flag from a setting, GOVERNS its lifecycle, and AUDITS dead toggles — it never becomes a second value tier (the value lives in the `ConfigSetting` store; the registry lives in code, because a flag is born and dies with the code it gates). Each `FeatureFlag` carries a `stage` (`FlagStage`: `DARK` → `SETTLING` → `REMOVE`), a `tracking_issue`, a `summary`, and an `off_value` (`False` for a positive-sense `*_enabled` flag, `True` for an inverted-sense `*_disabled` one). The **lifecycle** runs `DARK` (gated code in flight, ships OFF, enabled per-install for a trial) → `SETTLING` (trusted, default-enable imminent, flag survives as an escape hatch) → `REMOVE` (gated code permanent, the toggle is dead weight to delete). This is the typed-registry-plus-fitness-test idiom of `SETTING_HOMES` / `registries.COLD_HOOK_SETTINGS`: the conformance suite `tests/config/test_feature_flags.py` keeps every entry honest — each names a real bool-or-typed-mode `UserSettings` field registered in `OVERLAY_OVERRIDABLE_SETTINGS` (registration-drift closed like `registries.COLD_HOOK_SETTINGS`), carries a non-empty `tracking_issue` and a valid `stage`, and — the load-bearing Goodhart guard — a `DARK` flag's dataclass default MUST equal its `off_value`, so a dark feature can never ship default-ON without a code-reviewed stage demotion. Surfaces: `t3 config show` partitions flags OUT of the user-facing `intent` dump into a stage-labelled `flags` section (a temporary switch never reads as a knob to keep); `t3 <overlay> config_setting set|get <key>` appends the §Setting taxonomy governance trailer, which names the flag's stage and tracking issue among every other class the key holds; and `t3 <overlay> config_setting flags` is the read-only dead-toggle audit report that surfaces a `REMOVE`-stage flag LOUD. The live registry is empty; stage discrimination is tested over a mixed fixture so the lifecycle checks remain non-vacuous. A future graduation is a real code change: move its stage, rewrite its summary, and pin the default-ON value and exit from `dark_flags()` in conformance checks. `dark_flags()` is the query hook a later self-catching critic uses to tie a dark flag to the done-means-merged status of the code it gates. **Classification is mandatory, not optional:** every `require_*` `UserSettings` toggle must appear exactly once in `FEATURE_FLAGS` or in `DURABLE_GATE_SETTINGS` (the sibling frozenset naming the gate toggles that are durable operator policy — each gates a complete capability whose satisfying artifact has a producer command, or is a standing doctrine knob). An unclassified toggle turns the conformance suite RED; that hole is how a gate ships default-off and reviewed by nothing while its ON state would block every delivery.

**Every empty renders as its own kind.** `core.config_display.render_value` is the ONE value-to-display rule behind the settings editor, the read-only config surface and the Django admin. `None` reads as the em-dash — it is the one empty that means "no value here" — while `""`, `[]` and `{}` each name their own shape, so an empty list can never read as an unset value. A key the shipped file carries no entry for renders `NO_SHIPPED_DEFAULT` rather than a bare `none` that reads as a value. A free-text cell shows `SettingCell.editable`, which is the JSON literal except that an unset value renders as an empty box rather than the four letters `null`; `SettingCell.selected` keeps the literal so a `<select>` still matches its own `null` option, and the emptied-cell restore gesture is unchanged.

**Cadence is a derived grid, not an invented floor.** `loops.loop_cadence_editing.CADENCE_STEP_SECONDS` IS `timer_chains.IDLE_POLL_FLOOR_SECONDS`, not a second constant restating it: every loop rides a self-rescheduling `loop_timer` chain whose successor is held at that floor on every path that does not complete a clean tick (a held/not-due loop, a faulted tick whose anchor never moved, a cadence-less loop), so a sub-floor or off-grid cadence is honoured only while nothing goes wrong. Intervals must be positive multiples of the step, and an off-grid write is **refused** with a message naming the admissible values either side — never silently rounded, because storing a number the operator did not type is the same untruth the derivation removes. Rows written before the grid are REPORTED (`off_grid_cadences`, surfaced on the loops table) and left exactly as they are: only the operator knows what a 45s row meant. The bounds explanation is the table's legend once; a per-row note survives only where that row's bounds genuinely differ — a `cadence_is_floor` loop's registry maximum.

**A stored row's DIVERGENCE from the shipped default is reported, not just its value.** `ConfigSetting` holds deltas from the shipped defaults, and `config_setting get` answers only `[source: db, global]`, so `teatree.cli.doctor.checks_config_drift` gives a `t3 doctor` listing of every stored row whose value differs from its shipped default, naming key, scope, stored value and shipped value. It is **advisory and never gates the exit code**: most divergent rows are deliberate operator intent, and the finding is precisely that a drifted row and an intended one are otherwise indistinguishable. Values pass through the shared `core.config_display` masking taxonomy, so a drifted secret is still NAMED without either value reaching the output. A key the shipped file carries no entry for is skipped — there is no shipped value to diverge from, and the Personal/Secret keys absent by construction would otherwise bury the real findings.
