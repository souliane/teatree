# MCP tooling and permissions — the config surface

Which MCP integrations an overlay needs and which standing permissions make a
session friction-free are legitimately instance-specific. This page collects the
**actual** config surface in one place and points at the module that owns each
knob, so nothing here drifts from the code.

Companion reference: the recommended-but-never-shipped auto-mode set is
documented separately in
[`recommended-automode-authorizations.md`](recommended-automode-authorizations.md).
This page is the map; that page is the paste-ready list.

## 1. Publishing and approvals

The factory publishes and merges end to end (`/t3:rules`
§ "The Factory Publishes End to End"). Two approvals are always on: a substrate
merge needs a recorded human approver, and the `t3:answerer` capability drafts a
reply, DMs the user, and posts only on confirmation.

## 2. The one MCP server: teatree's own

teatree depends on exactly one MCP server, its own (§ 2.2). Every third-party
integration an overlay needs — Slack, Notion, GitLab, Sentry, SharePoint —
is a teatree MCP service tool group backed by teatree's own credentials, and a
`t3` CLI command; browser work is `t3 browser` (Playwright). Nothing depends on a
claude.ai-hosted or third-party MCP server, so nothing needs reconnecting after a
`/login` or a network change.

What teatree models, verified against code:

- An overlay declares the services it needs as data, in
  `OverlayConfig.required_third_party_services` (a set of
  `teatree.backends.types.Service`). The MCP server registers a service's tool
  group only when some registered overlay declares it, and resolves its client
  through `teatree.mcp.service_resolver.SERVICE_CLIENTS` — the first declaring
  overlay with configured credentials. A read whose scope belongs to one overlay
  (the GitLab assigned-issue list) resolves each declaring overlay paired with its
  own client instead.
- An overlay declares its messaging integration through `OverlayConfig`
  (`teatree.core.overlay.OverlayConfig`): `messaging_backend`
  (`"noop"` default, `"slack"` opt-in) and `slack_token_ref`. These are set as `UPPER_CASE` constants in an
  `overlay_settings` module or as `lower_case` keys in the overlay's
  DB `overlays` registry row. `t3 setup slack-bot --overlay
  <name>` provisions the Slack app and stores the two tokens in `pass`
  under `<slack_token_ref>-bot` / `<slack_token_ref>-app`.
- The plugin's own `settings.json` ships a **broad Bash `permissions.allow`
  / narrow `deny`** list (BLUEPRINT.md § 11.4) so every command teatree
  and its overlays legitimately invoke matches a static rule. It ships
  **no** `mcp__*` allow entries and **no** classifier `autoMode` /
  `defaultMode` block — by design (§ 11.4: plugin config is not
  self-modifiable by the agent; classifier rules stay per-user). The user
  allows teatree's own tools (`mcp__plugin_t3_teatree__*`) once in their own
  `~/.claude/settings.json`.

## 2.1 What `t3 doctor` checks

| Check | Verdict |
|-------|---------|
| `_check_teatree_mcp_registration` | WARN when the plugin-bundled `.mcp.json` no longer declares `teatree` as the one remote `http` server whose URL is the plugin option `mcp_url` (§ 2.2). |
| `_check_declared_services_configured` | FAIL for each service an overlay declares that teatree holds no credentials for, naming the service and the declaring overlays — resolved through the same `SERVICE_CLIENTS` builders the tools use. |
| `_check_teatree_mcp_liveness` | FAIL when the stdio `t3 mcp serve` a dispatch launches does not answer a real `initialize`, naming the cause and the remedy. |

Every tool on an MCP server other than teatree's own, reads included, is refused
at `PreToolUse` (`hooks/scripts/foreign_mcp_guard.py`). The refusal points to
`mcp__teatree__command_search` or the `t3` CLI. The separate Slack write guard
still runs before the blanket guard; teatree's own server is exempt by its exact
server name because its Slack tools use the same backends and egress gates.

## 2.1.2 Token-scope-failure cache

A backend call that fails on a missing OAuth **scope** is a hard config failure,
not transient — retrying it this loop process fails identically. The in-process
`teatree.core.intake.scope_cache` records each known-missing `(token_id, scope)` pair so
a guarded call short-circuits **pre-HTTP** on the second and later attempts
(`ScopeMissingError(cached=True)`, zero network), and the first failure emits
exactly ONE bot→user banner (idempotency key `scope_missing:<token_id>:<scope>`).
`token_id` is a sha256 fingerprint — the literal token never enters the cache, a
log line, or a banner. The Slack transport (`SlackHttpClient`) consults it via a
static method→scope map (`reactions:write`, `chat:write`); the cache resets each
tick (a new tick re-tests every scope) and `t3 doctor authorizations` clears it on
a re-check.

## 2.2 Teatree's own bundled structured-search MCP server

Teatree ships its own MCP server as a **plugin-bundled remote** server: a `.mcp.json` at the repo root (sibling of `.claude-plugin/`), the same convention official Claude Code plugins use for a bundled server, declaring one `http` entry whose URL is the plugin option `mcp_url` and whose header helper signs the request. Claude Code connects a plugin-bundled server automatically once the plugin is enabled, so no separate `claude mcp add` step registers this one. The server it reaches is `t3 mcp serve --http` on the factory; the factory's own dispatches launch `t3 mcp serve` over stdio themselves. Its tools surface as `mcp__teatree__*` and are **read + gate-preserving writes**, not read-only: ~13 read tools (`ticket_search`, `ticket_get`, `ticket_list`, `worktree_status`, `pr_for_ticket`, `task_list`, `loop_stats`, `command_search`, `config_setting_get`, `gate_status`, `factory_signals`, …) plus the write suite (`pr_create`, `pr_merge`, `notify_user`, `config_setting_set`, the review-post and per-service forge/slack writes). Each write wraps the exact seam the `t3` CLI calls, so the same FSM / merge / on-behalf / leak gates fire — the server does not expose an ungated write path. Per-service groups register only when an overlay declares the service.

`teatree.core.mcp_registration.verify_teatree_mcp_registration` is the structural check `t3 doctor check` (`_check_teatree_mcp_registration`) reads — the single chokepoint for what "correctly registered" means. Whether the server actually runs is the doctor's liveness check (§ 2.1).

## 3. Standing permission state

Teatree does **not** set `skipDangerousModePermissionPrompt` or
`skipAutoPermissionPrompt`, and teatree ships no `auto-approve-*.sh`
hooks. Day-to-day friction is removed instead by the broad
`permissions.allow` list in the plugin's `settings.json` (so the
classifier is never consulted for routine workflow) plus a **read-only**
suggestion pass: via `t3 doctor authorizations`, teatree detects which generic recommended auto-mode
authorizations are absent from the user's resolved `~/.claude/settings.json`
`autoMode.allow` and prints the paste-ready sentence for each missing one.

Source of truth: `teatree.cli.recommended_authorizations`
(`RECOMMENDED_AUTHORIZATIONS`, `find_missing_authorizations`,
`report_missing_authorizations`), registered as a `t3 doctor` command in
`teatree.cli.doctor`.
Detection never writes the user's settings file. The full set and the
rationale are in
[`recommended-automode-authorizations.md`](recommended-automode-authorizations.md).

## 4. Dev-environment lifecycle authorizations

Auto-approving `docker`, `pkill`, `docker compose`, lifecycle, and
verification commands is **not** something each overlay user builds from
scratch. It is one of the recommended generic authorizations:
`local-dev-lifecycle-commands` in
`teatree.cli.recommended_authorizations.RECOMMENDED_AUTHORIZATIONS`, which
covers `pkill, docker, docker compose, pipenv, playwright, npm, npx,
curl, sed` run as part of a t3 lifecycle or verification step. The
expected setup is to paste that suggested sentence into the user's own
`autoMode.allow`; `t3 doctor authorizations` reports it as missing until
present.

## 5. Self-modification of the t3 ecosystem

Standing authorization for the agent to edit teatree and overlay skill
files (and `~/.claude/settings.json` / `~/.claude/hooks/`, which teatree
manages) is the recommended `manage-claude-settings-and-hooks` and
`worktree-file-writes` authorizations (same module, same `t3 doctor
authorizations` flow). The agent-facing behaviour when the classifier
denies a call mid-session is the **Classifier Denial Protocol** in
`skills/rules/SKILL.md` — that section is canonical for *reacting* to a
denial; this page is about the *standing* config surface. Neither
duplicates the other.

## Quick map (key → owning module)

| Config surface | Where the user sets it | Code owner |
|----------------|------------------------|------------|
| Overlay messaging integration | `[overlays.<name>]` keys / `overlay_settings` module | `teatree.core.overlay.OverlayConfig` |
| Bash standing permissions | plugin `settings.json` (broad allow / narrow deny) | `settings.json` (BLUEPRINT.md § 11.4) |
| MCP / auto-mode permissions | user's own `~/.claude/settings.json` | not plugin-shipped, by design (§ 11.4) |
| Third-party services an overlay needs | `OverlayConfig.required_third_party_services` | `teatree.mcp.service_resolver.SERVICE_CLIENTS` + `t3 doctor`'s declared-services check |
| Account-switch recovery | `t3 setup recover-account-switch` | `teatree.core.account_switch` |
| Token-scope-failure cache | n/a — in-process, per loop tick; cleared by `t3 doctor authorizations` | `teatree.core.intake.scope_cache` |
| Teatree's own bundled MCP server | n/a — ships in `.mcp.json`, auto-starts with the plugin | `teatree.core.mcp_registration` |
| Recommended auto-mode set | suggested only — user pastes into `autoMode.allow` | `teatree.cli.recommended_authorizations` |
