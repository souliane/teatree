# Plugin Packaging Checklist

Verified failures from issue #3 shipping. Every item below caused a real breakage.

## Portable Package Shape

TeaTree is one plugin package with a native manifest wrapper:

- `.claude-plugin/plugin.json` for Claude Code
- `.claude-plugin/marketplace.json` for marketplace discovery from the Git repository
- shared `skills/`, `.mcp.json`, hook scripts, and policy code

The wrapper points at the repository root and does not duplicate the implementation.
Claude Code registration loads TeaTree's skills, MCP server, agents, and full hook
workflow.

## Claude Code Plugin Format

- `enabledPlugins` in `settings.json` is a **record** `{"path": true}`, not an array
- Plugin skills appear as `/skillname` with `(pluginname)` tag, not `/pluginname:skillname`
- Plugin agents are NOT slash commands — they're `subagent_type` values for the Agent tool
- `claude plugin validate <path>` checks the manifest — always run before shipping

## Plugin Install: installed_plugins.json Registration

A person installs the plugin straight from its Git repository with Claude Code's own plugin
install, which records it in `~/.claude/plugins/installed_plugins.json` and offers
its own update prompt. There is no factory clone on that machine.

On the factory, the agent-home stage registers the plugin with `installPath`
pointing at the image's source tree (`/src`, through the baked `/src/plugins/t3`
link):

```json
{"plugins": {"t3@souliane": [{"installPath": "/src", ...}]}}
```

## Post-Rename Verification

When renaming directories (e.g., `skills/t3:code/` → `skills/code/`):

- Check for **symlinks outside the repo** (e.g., `~/.claude/skills/t3:*`) — these break silently
- Use `command rm` (not bare `rm`) on macOS/zsh — aliases may prevent deletion
- Grep ALL consumers: settings.json hook paths, skill symlinks, tests, scripts

## External State Checklist

Changes that affect external state (outside the git repo) require manual verification:

- `~/.claude/settings.json` hook paths
- `~/.claude/skills/` symlinks
- `~/.agents/skills/` symlinks
- `~/.claude/plugins/installed_plugins.json` — the `t3@souliane` `installPath`
