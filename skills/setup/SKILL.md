---
name: setup
description: How a person gets TeaTree (the plugin, nothing else) and how the factory provisions its own agent home — plugin install, the remote MCP server, Slack provisioning on the worker, declared dependencies, and recommended auto-mode authorizations. Use when user says "setup skills", "install skills", "install the plugin", or asks how TeaTree gets onto a machine.
eval_exempt: installation and provisioning reference; no recurring agent decision surface
compatibility: Linux; a Claude Code plugin, and the factory runs on Kubernetes.
metadata:
  version: 0.0.2
---

# Teatree Setup

## Dependencies

None.

## On a person's machine: the plugin only

A person installs the `t3` plugin straight from its Git repository with Claude Code's
own plugin install. Claude Code records it in `~/.claude/plugins/installed_plugins.json` and offers
its own update prompt when new commits land. That is the whole install: there is no
factory clone, no `t3` command and no local factory on that machine.

The plugin brings the skills and a plugin-bundled `.mcp.json`
([a laptop runs only the plugin](../../docs/blueprint/agent-guide-runtime.md#a-laptop-runs-only-the-plugin-non-negotiable)). The `.mcp.json` entry is one remote `http` server
whose URL is the plugin option `mcp_url`, served by `t3 mcp serve --http` on the factory.
Claude Code connects it once the plugin is enabled, so the `mcp__teatree__*` tools are
reachable with no `claude mcp add` step. The hook set reaches only a factory home
(`docs/plugins.md` § "The factory hook set").

The MCP surface is **read + gate-preserving writes**: the read tools (`ticket_search`,
`ticket_get`, `task_list`, `command_search`, `gate_status`, …) plus the write suite
(`pr_create`, `pr_merge`, `notify_user`, `config_setting_set`, `task_create`, …). Each
write wraps the exact seam the `t3` CLI calls, so every FSM, merge, on-behalf and leak
gate fires identically. Use `command_search` to find which tool covers a task.

## On the factory: the agent-home stage

The factory runs on Kubernetes. Its init container runs `boot_converge agent-home`
(`src/teatree/boot/agent_home.py`), which installs the mandated skills, syncs the runtime
skill links, registers the `t3` and `pyright-lsp@claude-plugins-official` plugins and
writes `skills/ready` only when every mandatory step passed. The worker refuses to start
without that marker. Checks an agent on the worker can run:

```bash
glab auth status
t3 doctor check
```

Operational settings live in the teatree DB, e.g.:

```bash
t3 <overlay> config_setting set review_auto_daily_cap 10
```

### Declared dependencies — provisioned by agent-home, gated by doctor

| Surface | Declares | Provisioned by |
| --- | --- | --- |
| `apm.yml` → `dependencies.apm` | mandated skills (`ac-python`, `ac-django`, …), each pinned to a 40-hex commit | agent-home (`MandatedSkillProvisioner`) |
| `pyproject.toml` → `[tool.teatree.provisioning].required_binaries` | required tools (`direnv`, `git`, `jq`) | the factory image |
| `~/.claude/settings.json` → `enabledPlugins` | enabled agent plugins | agent-home (plugin registrars) |

A declared dependency that is not provisioned is a **hard FAIL** in `t3 doctor check`,
naming the dependency, the surface that declares it and the remediation. Agent-home
refuses any `apm.yml` entry that is not a 40-hex commit, and any pin that is also a branch
or tag name on its source, before the skills CLI runs.

### Slack integration (per overlay, on the worker)

Messaging is configured per overlay in the DB `overlays` registry row. Three commands
cover distinct phases and are not interchangeable:

- `t3 setup slack-bot --overlay <name>` — first-time bootstrap: registers the app and
  **captures** the bot (`xoxb-`) and app-level (`xapp-`) tokens into `pass`.
- `t3 setup slack-provision [--overlay <name>]` — the idempotent lifecycle pass: pushes
  the manifest, prints the OAuth reinstall URL, joins review channels, provisions the bot
  IM and **verifies** the personal token's scopes. It reads tokens; it does not capture them.
- `t3 setup slack-user-token` — (re)captures the personal user (`xoxp-`) token after a
  manual OAuth reinstall and verifies its scopes.

Token writes are prefix-validated and back up any prior value to a timestamped `pass` key
before overwriting. `t3 setup recover-account-switch` runs the doctor's
account-switch recovery on its own, after a `/login`.

## Recommended auto-mode authorizations

Teatree ships **no** classifier `autoMode` allow-list of its own (BLUEPRINT §11.4). It
documents a generic recommended set and detects, read-only, which entries are absent from
`~/.claude/settings.json` (`t3 doctor authorizations`, also surfaced by `t3 doctor check`).
The set and its rationale are in
[`references/recommended-automode-authorizations.md`](references/recommended-automode-authorizations.md);
how overlays declare their MCP and messaging integration is in
[`references/agent-mode-and-mcp-config.md`](references/agent-mode-and-mcp-config.md).

### Interactive permission mode

For the Claude session a person drives, set `permissions.defaultMode` to `auto` in
`~/.claude/settings.json`: every tool call passes a model classifier, so the session flows
without a prompt per call while nothing is blanket-approved. This is a suggestion, not a
gate.

Headless dispatch pins `--permission-mode` in `ClaudeAgentOptions`, and a Claude-backed
`t3 agent "<task>"` pins it on its `-p` argv, so headless work never inherits the
interactive choice. The pins are asserted by `tests/teatree_agents/test_runner_least_privilege.py`
and `tests/teatree_cli/test_cli_agent.py`.

| Context | Mode | Why |
|---|---|---|
| Interactive session (a person is present) | `auto` | classifier gates each call; no prompt spam, not allow-all |
| Bare `t3 agent` (no task argument) | the operator's own Claude setting | execs the configured interactive runtime with no mode flag |
| `t3 agent "<task>"` | unattended (pinned) | nobody is present to answer a denial |
| Headless write phases (`coding` / `planning` / `shipping` / `reviewing`) | `bypassPermissions` (pinned) | no human to approve a `Write` |
| The quarantined reader phase | `dontAsk` (pinned) | its tool set is meant to be empty, so default-deny is correct |

## Rules

- Never tell a person to clone the factory, install `t3`, or start a local factory.
- Do not reintroduce `T3_OVERLAY` as a required bootstrap concept.
- Do not scaffold shell wrappers or `project_hooks.py`. <!-- skill-symbol-ref: a legacy artifact named so it is never re-created; it must NOT exist -->
