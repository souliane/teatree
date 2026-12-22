<!-- markdownlint-disable MD041 MD033 -->
<p align="center">
  <img src="docs/logo.jpg" alt="teatree" width="260">
</p>

> [!IMPORTANT]
> **teatree is archived and no longer maintained.** What this page describes is built. But the code had just been
> through a heavy refactoring when I decided to rebuild the idea as a plugin for [Pi Roam](https://pi.dev/roam), so it
> was never properly tested or finalised afterwards. If you try it, expect problems.
>
> If you want to use something like this today, please take
> [Pi Roam Factory](https://github.com/souliane/pi-roam-factory) instead. This code stays here for the record.

# teatree

teatree is a code factory for projects that span several git repositories. A ticket goes in; reviewed, tested pull
requests come out, one in each repository the ticket touches. Agents write the code. Ordinary Python code decides what
may happen next. A person approves the start and the merge; the only work teatree starts by itself is the repair of a
fault it found and its own smoke test.

It creates synchronized worktrees across those repositories, provisions isolated databases and ports, drives the work
through plan → code → test → review → ship, and keeps enough durable state to survive a restart, a lost context or a
long wait. Under the hood it is a Django project on Kubernetes.

![The inbox of the dashboard: two questions with their reason, what is known, and a recommended answer](docs/pictures/inbox.png)

## A first ticket

1. Write an issue in your repository. Say what should be different and how one can tell.
2. In the dashboard's inbox, tell the coordinator: `start https://github.com/octocat/my-app/issues/1`.
3. Follow it on the board: planning, coding, testing and review, each by an agent of its own.
4. Answer its questions in the inbox. A merge waits for your yes.

[Install](docs/install.md) takes a fresh Linux server to that point.

## What it does

- Create ticket workspaces spanning the repositories the project declares.
- Provision isolated checkouts, databases and service ports.
- Run each phase as an agent in a pod of its own, with selected skills and explicit tool grants.
- Keep task claims, attempts, review evidence and delivery state across runs.
- Run loops that observe services and route admitted work.
- Bind a merge to a reviewed revision and recheck it before acting.
- Ask on the dashboard, with the reason, what is known and a recommendation. A chat
  such as Slack is optional.

GitHub and GitLab are the code hosts. Slack, Notion, Sentry, Microsoft 365 and Google Cloud can be connected too; none of
these connectors was tested again after the refactoring.

## Design choices

teatree keeps workflow state in a database so work can survive an interrupted agent run. Deterministic code owns
admission, lifecycle transitions and external action checks; skills guide the judgment and editing inside a phase. Settings
adapt that machinery to a project's repositories and services.

This needs a database, a worker and reconciliation between local and external state. For a small change that fits in
one conversation, those costs may outweigh the benefit. The
[architecture overview](docs/blueprint/system-overview.md) explains the boundaries, runtime path and tradeoffs.

## What runs where

```mermaid
flowchart LR
  you([You]) <--> dash[Dashboard]
  subgraph k8s["One instance, on Kubernetes"]
    dash <--> db[(PostgreSQL)]
    worker[Worker] <--> db
    worker -- starts and checks --> run["One pod per agent run"]
  end
  worker <-- issues, branches, pull requests --> forge["GitHub or GitLab"]
```

- **The dashboard** is where questions arrive, where you write to the coordinator and where you follow the work. A chat
  such as Slack is optional.
- **The worker** runs the loops: small jobs that take in tickets, follow up on pull requests, review and merge. It and
  its forge writer push, comment and merge; an agent can't.
- **A run pod** holds one agent and the checkouts of its ticket. It has no access to the database, holds no credential
  that can push, and reaches only the hosts you list.
- **PostgreSQL** keeps every ticket, run, review and question, so a restart loses nothing.

## The runtime path

```mermaid
flowchart LR
    Input[Issue or incoming event] --> Record[Durable ticket and task]
    Record --> Admit[Admission and checkout checks]
    Admit --> Agent[Agent runs a phase]
    Agent --> Evidence[Structured result and evidence]
    Evidence --> Transition[Guarded lifecycle transition]
    Transition --> Record
    Transition --> Delivery[Reviewed pull request]
```

The Django application stores the work records. Worker timers run independently of an open agent conversation. Scanners
turn external or local observations into signals, and dispatch code decides which observations create work. The task
runner claims admitted work, runs the selected phase and records its outcome.

[Delivery state](docs/blueprint/lifecycle-fsm.md), [agent execution](docs/blueprint/agents-and-mailbox.md) and
[worker lifecycle](docs/blueprint/deployment.md) explain their runtime relationships.

### Three boundaries

- **The lifecycle boundary** separates a proposed outcome from an accepted transition. Finishing a model turn does not
  itself establish that code was tested, reviewed or merged. The recorder validates the phase's result and its evidence
  before it advances the durable state.
- **The project boundary** is the instance's configuration. It supplies repositories, provisioning and service choices;
  project-specific values stay out of the generic code. External reads and writes pass through a typed adapter rather
  than being reimplemented for each project.
- **The execution boundary** is a harness session. The runner consumes a common session interface, while the configured
  backend supplies the model transport, tool translation and continuation behavior. This keeps the durable work model
  independent of one agent runtime.

## Core concepts

Teatree coordinates work through **four state machines**. Each transition is a typed code path with tests, not a prompt
the model might skip.

**Ticket** tracks a unit of work from intake to delivery. The lifecycle phases (ticket → code → test → review → ship)
drive the corresponding ticket states. This is the main path, without the shortcuts that reconcile work done outside the
factory:

```mermaid
stateDiagram-v2
    [*] --> not_started
    not_started --> scoped : scope
    scoped --> work_started : start
    work_started --> plan_recorded : plan
    plan_recorded --> coded : code
    coded --> tested : test
    coded --> work_started : rework
    tested --> self_reviewed : review
    tested --> coded : address_self_review
    self_reviewed --> pr_opened : ship
    self_reviewed --> work_started : rework
    pr_opened --> review_requested : request_review
    pr_opened --> work_started : reopen
    review_requested --> merged : mark_merged
    review_requested --> work_started : reopen
    merged --> retro_recorded : retrospect
    retro_recorded --> delivered : mark_delivered
```

**Worktree** is one repo checkout inside a ticket's workspace.

<details>
<summary>The states of a worktree</summary>

```mermaid
stateDiagram-v2
    [*] --> created
    created --> created : teardown
    created --> provisioned : provision
    provisioned --> created : teardown
    provisioned --> provisioned : db_refresh
    provisioned --> provisioned : provision
    provisioned --> services_up : start_services
    services_up --> created : teardown
    services_up --> provisioned : db_refresh
    services_up --> provisioned : start_failed
    services_up --> provisioned : stop_services
    services_up --> services_up : start_services
    services_up --> ready : verify
    ready --> created : teardown
    ready --> provisioned : db_refresh
    ready --> provisioned : stop_services
    ready --> services_up : start_services
    ready --> ready : verify
```

</details>

**Task** is a claimable work unit with a lease and a heartbeat.

<details>
<summary>The states of a task</summary>

```mermaid
stateDiagram-v2
  [*] --> pending
  pending --> claimed: claim
  claimed --> completed: success
  claimed --> failed: error
  claimed --> pending: lease_expired
```

</details>

**PullRequest** tracks delivery state on the code host.

<details>
<summary>The states of a pull request</summary>

```mermaid
stateDiagram-v2
    [*] --> open
    open --> review_requested : request_review
    open --> merged : mark_merged
    open --> closed : mark_closed
    review_requested --> approved : approve
    review_requested --> merged : mark_merged
    review_requested --> closed : mark_closed
    approved --> review_requested : lose_approval
    approved --> merged : mark_merged
    approved --> closed : mark_closed
    merged --> closed : void_merge
```

</details>

Every state change goes through a method with code behind it. `Ticket`, `Worktree` and `PullRequest` use
`django-fsm`-style `@transition` decorators that declare the legal source and target states: `Ticket.code()` requires
`state == PLAN_RECORDED`, `Ticket.ship()` requires `state == SELF_REVIEWED`, and so on. `Task` moves through guarded
methods (`claim`, `complete`, `fail`, `reopen`) that take a row lock and a lease, raising `InvalidTransitionError` on an
illegal move. Agents do not write to these fields directly; they call the transition, and the transition enforces its
own preconditions. The full diagrams are generated from those
decorators: [ticket](docs/generated/diagrams/ticket-lifecycle.md),
[worktree](docs/generated/diagrams/worktree-lifecycle.md) and
[pull request](docs/generated/diagrams/pull-request-lifecycle.md).

Agents read skills for the *creative* work (writing code, reviewing a diff, choosing how to test); deterministic code owns
the *mechanical* work (branching, ports, databases, pipeline waits, the push and the merge).

## Three tiers

### 1. The core and its `t3` command

Everything deterministic is ordinary code: state machines, port allocation, database provisioning, worktrees, pull
request validation, the sync with the code host. No prose, no model variance. The `t3` command and the dashboard are two
ways into the same code.

### 2. Loops and the dashboard

One worker drives the day. It runs one timer per enabled loop, each at its own pace, so the loops run with nobody signed
in. Every tick fans out to scanners that watch assigned issues, open pull requests, reviews that wait, messages and the
task queue. What they find becomes work, a question in the inbox or nothing.

![The Loops page: each loop with one sentence, when it last ran and when it runs next](docs/pictures/loops.png)

### 3. Skills and hooks

Each skill covers one phase and holds the method an agent needs to do it well: test-driven development, debugging, review
checklists, verification. Hooks check what an agent is about to do before it does it.
The same skills and hooks install into your own Claude Code as a [plugin](docs/plugins.md), with a status line.

```mermaid
graph LR
  ticket["ticket<br/>(intake)"] --> code["code<br/>(implement)"]
  code --> test["test<br/>(verify)"]
  test --> review["review<br/>(inspect)"]
  review --> ship["ship<br/>(deliver)"]
  retro["retro<br/>(on request)"] -.-> ticket

  ship --> rr["review-request<br/>(notify)"]
  debug["debug<br/>(troubleshoot)"] -.-> code
  debug -.-> test
  workspace["workspace<br/>(provision)"] -..-> code & test & review & ship
```

## Workflow guarantees

A few rules are non-negotiable. Each one prevents a specific class of failure:

- **PRs go through the CLI.** Creating one by hand skips the shipping gate (testing and reviewing phases), the visual QA
  gate and the title and description validator.
- **The review phase is satisfied by an independent agent, not by self-review.** The implementer's context carries the
  same blind spots that allowed the gap. ([code](src/teatree/core/merge/factory_judgement.py),
  [test](tests/teatree_core/merge/test_factory_judgement.py))
- **A merge is bound to the commit that was reviewed.** If the branch moves in between, nothing merges.
  ([how](docs/blueprint/merge-keystone.md), [test](tests/teatree_core/merge/test_sha_bind.py))
- **A changed page needs a browser test that ran,** with pictures on the pull request.
  ([code](src/teatree/core/gates/e2e_mandatory_gate.py), [gates](docs/gates.md))
- **A state changes through a guarded transition.** An agent can only propose one, so the conditions always run. The few
  direct writes repair a record that no longer matches the forge ([code](src/teatree/core/models/ticket_status.py)).
- **Mass renames and cross-cutting refactors require an exhaustive sweep before "done".** The agent searches every
  surface form (plain, quoted, attribute access, CamelCase variants, sibling repos) and confirms zero hits.
- **A pull request from a fork never merges by itself.** The same holds when its origin can't be read: a person decides
  ([code](src/teatree/core/merge/authorization.py)).

The CLI enforces what it can mechanically; the skills carry the rest.

## One core, any project

The core is generic: it knows no repository, CI or environment by name. An instance declares its repositories, how each
is set up and tested, and its rules as [settings](docs/blueprint/configuration.md), and adds skills of its own per step.

## Project structure

The [generated package map](docs/generated/package-map.md) lists the source packages and their declared purpose. The
[system overview](docs/blueprint/system-overview.md) explains how those parts work together.

## What this shape costs

Durability requires a database, migrations and reconciliation after interrupted external operations. Independent work
requires checkout custody, resource admission and explicit evidence. These mechanisms add more moving parts than a
single agent conversation, but make work inspectable and resumable across runs.

## Limits

- It is Linux only and needs Kubernetes, because every agent runs in a pod of its own. The installer sets up one
  server with k3s; the [manifests](docs/deploy.md) are plain Kubernetes, 1.30 or later, and run on another cluster too.
- An instance is made for one team. Many separate users were a direction, not a feature.
- The connectors for Slack, Notion, Sentry, Microsoft 365 and Google Cloud are in the code, but nobody has tested them
  since the refactoring.
- It is large: about 580,000 lines of code and 1.1 million lines of tests, most of it written by agents.
- What was planned, how much of it was built and what never will be is listed in [one issue](https://github.com/souliane/teatree/issues/1).

## Read on

[How it works](docs/blueprint/system-overview.md) · [The dashboard](docs/dashboard.md) ·
[Messages to a running agent](docs/blueprint/agents-and-mailbox.md#live-agent-mailbox) ·
[What an instance trusts](docs/security.md) · [How to change it](docs/contributing.md) ·
[All documents](docs/index.md)

Built by Adrien Cossa, [agentically-yours.com](https://agentically-yours.com). The name is short for **TEA**'s
**E**xtensible **A**rchitecture for work**tree** management. MIT license, see [LICENSE](LICENSE).
