# TeaTree

TeaTree provides the `t3` CLI and a Claude plugin (skills, agents, hooks).

A person installs the plugin straight from its GitHub marketplace with Claude Code's own plugin
install, and reaches the factory over its remote MCP server. There is no `t3`
and no factory clone on that machine. This APM package exists to declare
TeaTree's external framework companions (the skills listed in `apm.yml`) so
`apm install -g <owner>/<repo>` pulls them in.

Install:

```sh
apm install -g <owner>/<repo>
```
