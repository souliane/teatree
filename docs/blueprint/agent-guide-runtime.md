# Factory runtime and instance packages

## Core and instance packages

A **core need** is fixed in the file that holds it, with a test in `tests/`. A need of the running instance goes in one of the instance packages; behaviour that differs between instances is a database setting or a
skill, never code that names a customer.

Core never imports the instance packages (`teatree.instance_packages.INSTANCE_MODULES`). `tach.toml` holds runtime and type-only import edges and forbids cycles (`uv run tach check`, the `tach` hook). Add a new module to it by hand: `uv run tach sync` only rewrites `depends_on`, so
review its diff; `tests/scripts/test_tach_boundaries.py` fails on an unlisted top-level module. Import Linter keeps the runtime-only boundaries in `pyproject.toml`, including
transcript retention’s app-registry lookup and review claim signal annotations.

## Path map

| Path | Owner | What it is |
|------|-------|------------|
| `src/teatree/<instance package>/` | instance | the packages listed in `src/teatree/instance_packages.py`: the Django app `teatree.ops` and the instance features |
| `src/teatree/` (the rest) | core | the factory core |
| `tests/` | core, instance | the test suite, mirroring `src/` |
| `skills/ agents/ hooks/ evals/ dev/ e2e/ docs/ scripts/ deploy/` | core and instance | the plugin surface and tooling; `hooks/factory-hooks.json` is the hook set a factory home registers, and the plugin registers none |
| `.claude/settings.json`, `.claude-plugin/plugin.json`, `output-styles/` | instance | this repo's own Claude Code hooks; the plugin manifest, whose `userConfig.mcp_url` is the one place the MCP server's placeholder address is written (`.mcp.json` registers that one remote server); output styles (`teatree.md` is forced in every plugin session) |

## User secrets are mounted dynamically (Non-Negotiable)

A user secret holds one person's own account: a GitLab, Slack, Notion or Microsoft token, a Claude login, an API key. It is the secret-store entry `factory-user-<kind>-<handle>` (`secret_registry.user_secret_id`), which its owner creates
on `/dash/me/secrets/` or with the MCP tool `secret_write`, both through the secret writer. Every other account is a service account, held in a factory secret `factory-<name>`.

- All user secrets of a kind reach a role through one ExternalSecret that finds them by name prefix (`^factory-user-<kind>-`) and is projected whole, so a new person needs no deployment change.
- The Outlook tools read a person's own mail and calendar this way (`teatree.outlook`).
- The code picks the acting person's file at run time, by handle (`secret_registry.cluster_id`), and reads it at each use. A rule that limits whose secret a reader may use is enforced there.
- No deployment configuration (a GitOps repository, a chart, a manifest, an ExternalSecret, an `items:` list, an environment variable) ever names a person or mounts one person's secret.

A person's Claude login that Anthropic refuses is signed in again over the messenger (`user_secrets.claude_relogin`). The factory runs
`claude setup-token` itself, sends its sign-in link to the person on a card, and types the code they send back on that card into the same
command: only their own reply counts, only once, only within the ten minutes the command keeps the sign-in open, and only a code whose
state matches the link. The new login replaces the refused one under the same label, its usage is read, and the reply on the card says
whether it works again. A sign-in nobody answers closes its card, and the same login is not asked about again until its person answers.

`tests/teatree_secret_store/test_secret_registry.py::TestNoPersonInDeployment` fails on a concrete `factory-user-<kind>-<handle>` in any file of this repo outside the tests. It cannot read a GitOps repository kept elsewhere: a change
there is held to this rule by its author and its reviewer.

## A laptop runs only the plugin (Non-Negotiable)

A laptop runs only the Claude Code plugin, a thin client of the factory's MCP tool server over its remote transport, and,
for an admin who wants one, `t3` aliases that execute on the factory. No teatree Python, database or hook runs on the
laptop: what the plugin runs there is two shell scripts, the MCP sign-in header helper and the status line. Everything a person uses ships one of three ways: from the factory itself, in the plugin (one remote MCP entry,
the skills), or as an optional tip in the docs. No plugin manifest, MCP entry or required setup step may call `t3`, start
a worker or bring up a container, and the plugin registers no hook: the hook set reaches only a factory home
([The factory hook set](../plugins.md#the-factory-hook-set)). The remote alias tip and the rights it needs are in
[`docs/plugins.md`](../plugins.md#optional-a-remote-t3-command). The plugin ships a shell status line that reads the
factory's figures over that same MCP endpoint ([The status line](../plugins.md#the-status-line)).
`tests/teatree_cli/test_laptop_needs_nothing_local.py` fails when one of those surfaces calls `t3`, starts a factory or
registers a hook, and `tests/teatree_quality/test_laptop_install_docs.py` when the install steps ask for something local.

## The two MCP layers

The factory and the plugin call only the factory's own MCP server (`t3 mcp serve`, with its own Slack, Sentry, GitLab and Notion tokens) and CLI; a hosted Claude app's same-named connectors do no work here. Once a session loads
`/t3:interactive`, the plugin refuses every other server's tools (`hooks/scripts/foreign_mcp_guard.py`).

## Instance configuration

What differs between instances comes from database settings and skills; code never branches on a customer. The built-in instance configuration (BLUEPRINT.md § 6) must be **import-safe before `django.setup()`**: no module-level
ORM import in its import chain (`if TYPE_CHECKING:` imports, ORM access inside function bodies), guarded by `tests/teatree_core/test_overlay_ep_import_pre_django.py`. It answers project-shaped questions; anything that calls a
platform API (HTTP, `glab`, an SDK client) belongs on a core backend protocol. A backend that syncs external data subclasses `SyncBackend` (BLUEPRINT.md § 7): `sync()` and `is_configured()` are `@override` instance methods, helpers are classmethods, and no module-level functions.

## Agent Runtime

Headless tasks drive an in-process agent session (`src/teatree/agents/runner.py`) behind the `Harness` seam (`src/teatree/agents/harness.py`), whose backend the `agent_harness` setting selects: `claude_sdk` (a `claude-agent-sdk`
client) or `pydantic_ai` (an OpenAI-compatible endpoint). Both yield the same message vocabulary, so the driver never special-cases the transport. The runner validates the result envelope against `result_schema.py`, reroutes a
result carrying `needs_user_input: true` to the user-input queue and stores the parsed result in `TaskAttempt.result`. `Task.session_continuation` decides which conversation a dispatch continues (`parent`, `self` or `fresh`);
`pydantic_ai` rehydrates its history from `src/teatree/agents/pydantic_ai_resume.py`. Per-phase model overrides come from `src/teatree/agents/model_tiering.py`.

Skills in `skills/*/` reach a session through the plugin. A skill whose description says "Auto-loaded as a dependency" is not user-invocable: other skills load it through `requires:` in their frontmatter.

## Working on Skills

A skill gap is fixed through ticket work in `skills/*/`; `/t3:retro` only records lessons on the dream ledger when the owner or the coordinator asks. Skills never name a specific project or customer; project knowledge lives in an instance's own skill repository or its database settings. After changing skills, commit, then run
`t3 tool verify-gates --expect-sha <head>` and report the measured SHA with its exit code.

**The factory never reads assistant memory as a functional input (Non-Negotiable).** Every state the factory needs resolves from its own stores (`ConfigSetting` / `LoopState`, `pass`, repo config), never from `MEMORY.md` or a memory
directory (BLUEPRINT §17.1 invariant 14, pinned by `tests/test_no_agent_memory_dependency.py`).
