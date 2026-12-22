# How teatree fits together

The factory coordinates development work that spans repositories and agent runs.
Its durable unit of delivery is a ticket. A ticket connects the requested work,
isolated checkouts, execution attempts, evidence and resulting pull requests.
An agent supplies judgment and edits; deterministic code owns the transitions
that make those edits eligible for delivery.
The [package map](../generated/package-map.md) shows the current source areas, and the
[dependency graph](../dependency-graph.md) the import edges between them.

## What runs where

An instance is one namespace on [k3s](../install.md), on one server.

| Part | What it does |
|---|---|
| The admin pod | serves the dashboard: the board, the live view, the inbox with its questions, and the conversation with the coordinator |
| The worker pod | runs the loops, decides which work is admitted, starts the run pods, checks what they return, and does every push, comment and merge |
| A run pod | one agent run, and nothing else. It mounts no secret and has no access to the factory's database, reaches only the hosts of an allowlist, and ends with its run |
| PostgreSQL | every record: tickets, runs, reviews, questions, settings |
| The egress proxy | the run pods' only way out |

GitHub holds the issues, the branches and the pull requests. The dashboard is the place for questions and messages; a
chat, when one is connected, shows the same cards and takes the same answers.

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

The Django application stores the work records. Worker timers run independently
of an open agent conversation. Scanners turn external or local observations into
signals, and dispatch code decides which observations create work. The task
runner claims admitted work, runs the selected phase and records its outcome.
See `src/teatree/core/models/ticket.py::Ticket`,
`src/teatree/core/models/task.py::Task` and
`src/teatree/loop/dispatch.py::dispatch`.

When a GitHub delivery is missed, replay reads the check suites for each changed pull request’s head.
It follows every result page before advancing the repository cursor. An incomplete listing keeps the cursor in place
for the next scan. Polling and delivery share the same event key, so retrying a scan can reuse an existing event.

By default, planning, coding, testing and reviewing transitions schedule the
next worker. Manual delivery can use
`lifecycle visit-phase --no-schedule-followup` to record the visit and attempt
the same guarded transition without scheduling that follow-up worker. The
normal transition gates and independent review requirements still apply. See
`src/teatree/core/management/commands/lifecycle.py::Command`.

## Three boundaries

The lifecycle boundary separates a proposed outcome from an accepted transition.
Finishing a model turn does not itself establish that code was tested, reviewed
or merged. The recorder validates the phase's result and its evidence before it
advances the durable state.

The project boundary is an overlay. It supplies repositories, provisioning and
service choices through a composed interface; project-specific values stay out
of the generic factory. The service boundary is a backend protocol. External
reads and writes pass through a typed adapter rather than being reimplemented
inside each project. See `src/teatree/core/overlay.py::OverlayBase` and
`src/teatree/core/backend_protocols.py::CodeHostBackend`.

The execution boundary is a harness session. The runner consumes a common
session interface, while the configured backend supplies the model transport,
tool translation and continuation behavior. This keeps the durable work model
independent of one agent runtime. See
`src/teatree/agents/harness.py::Harness`.

## What this shape costs

Durability requires a database, migrations and reconciliation after interrupted
external operations. Independent work requires checkout custody, resource
admission and explicit evidence. These mechanisms add more moving parts than a
single agent conversation, but make work inspectable and resumable across runs.

[Delivery state](lifecycle-fsm.md), [agent execution](agents-and-mailbox.md) and
[worker lifecycle](deployment.md) explain their runtime relationships.
