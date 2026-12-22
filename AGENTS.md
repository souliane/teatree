# Working on teatree

The rules for everyone who changes this repository, person or agent. Read [`skills/rules/RULES.md`](skills/rules/RULES.md)
first: the nine always-on rules every agent follows, ranked by importance.

teatree is one Django project: a Python package (`src/teatree`, entry point `t3_bootstrap:main`), the workflow skills
that guide its agents (`skills/`) and the hooks that check them (`hooks/`). A running instance is called a factory. The
[README](README.md) says what it does, the [system overview](docs/blueprint/system-overview.md) how it fits together,
and the [blueprint](docs/BLUEPRINT.md) states the architecture and its rules. Where a document and the code differ, the
code is right and the document gets fixed.

## First Principles

1. **No regression.** A fix comes with a test that failed before it. A fix to what an agent does comes with an eval.
   Prefer integration tests to unit tests, and browser tests where only a browser shows the behaviour.
2. **Code gets better with every change.** Names, types and structure carry the meaning. A comment says only what the
   code can't: a reason that isn't obvious, a measured constant, a deliberate divergence.
3. **Enforce rules in code.** A rule a program can check becomes a check, and its prose is deleted. Written
   instructions are for what no program can decide.
4. **Checks are the safety net, not the design.** They catch what the design failed to prevent. An agent still gets the
   instruction first, because a refusal after the fact costs a repair cycle.
5. **Little human intervention.** Every question to a person has a cause that can be removed. What a change adds is on
   by default, not left for somebody to switch on later.
6. **The system repairs itself.** A failure that only a person can notice is not handled yet.
7. **What is tested is what runs.** Versions are pinned, tests take the real path, and a flaky test is a defect.
8. **Known gaps are closed in the same pull request.** No `TODO`, no follow-up issue, no "phase 2" for something the
   change itself leaves broken.
9. **One change, one pull request per repository.** No stacked pull requests and no staged rollout.
10. **Work ends when it is finished.** What an agent has understood it implements, and doesn't hand on.
11. **Attention is scarce.** Ask only what needs a person's decision. Decide the rest and write down why.

**What 8-10 bind — and what they do not.** They cover what the change touches: what it leaves broken, half done or
contradicted. A gap beyond that is named in the pull request. They grant no authority: the author of a change never
reviews it, a reviewer reports and doesn't fix, and every approval still holds (creating issues, plan files, writes to
a remote database, posts in somebody's name, merges). Stopping at a gate to ask is a finished step.

## Guides by task

Run `bash dev/test-affected.sh` for the tests a change affects, and read the guide for the area first.

| Area | Guide |
|---|---|
| Commands, local stacks, writing tests, code quality, renaming symbols, reused tickets | [Development and testing](docs/blueprint/agent-guide-testing.md) |
| Models and migrations, the admin, database configuration, where a new command belongs | [Models, migrations and management commands](docs/blueprint/agent-guide-data.md) |
| Core and instance packages, secrets, the plugin, the MCP server, the agent runtime, skills | [Factory runtime and instance packages](docs/blueprint/agent-guide-runtime.md) |

Development is allowed by default. [The hook rules](hooks/CLAUDE.md) name the few things a gate may refuse; a gate that
refuses ordinary work is a bug to fix.

## Questions to the owner

The owner of an instance decides product direction and four things besides: spending money, losing work that exists on
no remote, widening access or the use of a credential, and what is said to other people in their name. Everything
technical (migrations, lint waivers, type pins, commits, retries, test data) is decided by the agent and its reviewer,
with the reason written down.

Before asking, read the recorded answers and the standing rules, and don't ask again what they settle. A started ticket
that stops is retried and debugged once before it becomes a question.

## Repo Change Safety

Never create a plan, memory, journal or instruction file here without explicit approval; a plan is recorded on its ticket.

## Issue Creation

- **Ask before creating an issue**, with its title and a summary.
- **Search the open backlog first and extend an issue that fits.** `gh issue list` shows 30 rows by default: pass
  `--limit 500`. New evidence and acceptance criteria go into the body of the existing issue.
- **The description is the specification.** Record a requirement or a decision there with
  `t3 teatree ticket comment <url> --purpose requirement|change_request|scope_change|decision`; `--purpose status|evidence`
  posts a comment.
- **One issue per root cause**, not per finding. An unrelated defect in another subsystem gets its own.
- **Keep it generic.** This is a public repository: no names of customers, colleagues, private projects or hosts.
- **Link commits to issues** in the body: `Fixes #<n>` closes the issue on merge, `Relates-to #<n>` doesn't.
