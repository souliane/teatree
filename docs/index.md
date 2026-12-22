# teatree

> **teatree is archived.** It gets no more fixes, security fixes included, and was never properly tested after its last
> refactoring. Think twice before you give it a token or a login that matters.

teatree runs software work with AI agents across several GitHub repositories. A ticket goes in; reviewed, tested pull
requests come out. Agents write the code, each run in a pod of its own. Ordinary Python code decides what may happen next,
and a person approves the start and the merge; the only work teatree starts by itself is the repair of a
fault it found and its own smoke test.

Everything the system knows is a record in a PostgreSQL database: the ticket, each run of an agent, what a review found
and at which commit. Work survives a restart, and every step can be looked up afterwards.

## Read this first

1. [How it works](blueprint/system-overview.md): the parts, the path of a ticket and what this design costs.
2. [Install](install.md): a Linux server with k3s, from nothing to a first ticket.
3. [The dashboard](dashboard.md): where people follow the work, answer questions and write to the coordinator. A chat,
   when one is set up, only mirrors it.
4. [How to change it](contributing.md): a clone, the tests and the rules.
5. [Security](security.md): what is trusted and what is checked.

## Three parts worth a closer look

- [The lifecycle of a ticket](blueprint/lifecycle-fsm.md): an agent proposes a result, and a guarded transition accepts
  or refuses it.
- [Merge authorization](blueprint/merge-keystone.md): a merge is bound to the exact commit that was reviewed.
- [Evidence and gates](blueprint/quality-gates.md): what each check proves, and where it doesn't apply.

## Reference

The other pages describe one mechanism each, for when you need it. Start with the
[command line](generated/cli-reference.md), the [settings](generated/settings-reference.md), the
[gates](gates.md) or the architecture and its rules, the [blueprint](BLUEPRINT.md). The pages under `generated/` are written
from the code, and CI refuses one that is out of date.

## Limits

An instance runs on one Kubernetes node and is made for one team; serving many separate users is a direction, not a feature.
For a small change that fits in one conversation with an agent, it is more machinery than you need. GitLab, Slack, Notion,
Sentry, Microsoft 365 and Google Cloud can be connected too; GitHub with the dashboard is the way this site describes
first.
