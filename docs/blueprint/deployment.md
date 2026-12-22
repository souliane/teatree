# Worker and checkout lifecycle

The worker owns automated cadence. A checkout owns an isolated working tree.
Neither should depend on one open conversation staying alive: the worker reads
durable records, while checkout custody keeps concurrent runs from authoring
the same tree.

## From installation to admitted work

```mermaid
flowchart LR
    Install[Install and migrate] --> Seed[Seed shipped definitions]
    Seed --> Ready[Verify runtime readiness]
    Ready --> Worker[Worker and loop timers]
    Worker --> Admit[Admission checks]
    Admit --> Checkout[Claim registered checkout]
    Checkout --> Run[Run phase and settle custody]
```

Before a container starts its role, the entrypoint's role check (`teatree.deploy_roles.ROLE_NEEDS`) looks for every module the role runs or loads and every program it executes (the agent program in a run pod, `t3`, `squid`), without importing or running any of them; a missing one stops the role at boot and is named. A test holds that table to what each arm of `deploy/image/entrypoint.sh` starts.

The runtime image installs the pinned gitleaks binary during its build. A worker with a fresh home can scan its first push offline. The hook verifies the binary against the same digest it uses for local installs.

The installation and the running worker have distinct readiness checks. A setup
command can validate configuration and installed skills without proving that a
particular worker process has started. The worker commands separately verify
its live state; see `src/teatree/cli/worker.py::status_command`.
What only the running worker can answer (its connectors, the model credential, skills,
loops and forge reach) is one row each of `teatree.box_probe`, printed by
`t3 teatree box probe`. A row never carries a client library's exception text, which
can quote the refused request with its token.

Loop definitions and mode presets provide the cadence and admission mask. The [loop roster](../generated/loop-roster.md) is generated from the shipped definitions. [Loop topology](loop-topology.md) explains timer reconciliation and dispatch.

## A checkout is more than a directory

A ticket's worktree is registered with its repository, branch and lifecycle
state. Provisioning prepares the project's required services and runtime data.
Worktree state is represented by
`src/teatree/core/models/worktree.py::Worktree`.
The workspace CLI creates and registers checkouts through the normal project
provisioning path.

Writing work also needs occupancy and process/state checks. A directory that
cannot be resolved in one execution venue is not therefore proved deleted.
Cleanup preserves work when the acting venue cannot establish that it is safe
to remove. [Checkout occupancy](worktree-occupancy.md) describes the custody
proof and the difference between an expired claim and disposable work.

## Generation changes must preserve handoff

A deployment can stop admitting work while allowing already-running tasks to
settle. Generation identity distinguishes the old process group from its
replacement, and readiness checks prevent a stale process from silently
operating against an incompatible installation. Recovery and reconciliation
keep their recorded evidence instead of assuming a restart completed every
external action.

These controls require process, filesystem and database observations. Their
failure state is explicit uncertainty or a named hold, rather than a guess that
an unreadable resource is absent. [Generation detail](worker-generations.md) provides the operational procedures.

## Deployment modes

An instance is one of two deployments, named by `FACTORY_DEPLOYMENT_MODE` in its environment
(`src/teatree/deployment_mode.py`, the one home of the mode and of the switches it fills in):

- `company`, the default: the instance has identities of its own (bot accounts) and runs on shared infrastructure.
  Every switch keeps the behaviour it has without the mode.
- `personal`: the instance acts as one person, with that person's own credentials, on one host.

Unset or blank is `company`. Any other value stops every role in the entrypoint, which runs
`python -m teatree.deployment_mode check` before it starts anything and exits 64.

The first init records the mode in the control database, right after its migrations
(`python -m teatree deployment_mode record`, table `teatree_deployment_mode_record`, one row). From then on every
role that reaches the control database checks its setting against the record before it starts
(`python -m teatree.deployment_mode_record check`, read without Django, `deployment_mode.start_refusal`) and exits 64
with the reason when the record is `personal` and the setting is unset, or when the setting names the other mode. A
`company` record with the setting unset starts as before, and so does a role with no control database or a database
whose table does not exist yet; a database that cannot be read is reported and the role starts on its setting. The
first record trusts the setting the first init ran with.

To change the mode, an admin first changes the record from the running admin pod
(`python -m teatree deployment_mode change personal`, or `company`), then sets `FACTORY_DEPLOYMENT_MODE` in the
instance's kustomization, applies it and restarts the roles. A role that restarts in between refuses to start until
the setting matches the record. A switch that is blank after
stripping counts as unset, like the mode. A *default* row takes the mode's value only where the switch is unset, so
a set value always wins, `on` included. A *floor* row is on in `personal` whatever it says; elsewhere `off` is off.

The same `deployment_mode.SWITCHES` table names six behaviour differences. They govern whose account acts,
whether colleagues see a factory name, whose approval a change needs, which reviews enter the queue, when a start
card is required, and who can act as the sole admin over stdio. Each row names its reader. `holds(difference)` applies
the personal rule when the mode is unreadable. Binding an admin identity requires a confirmed personal mode and the
explicit stdio setting. In personal mode, a signed-in dashboard order can approve a start when an operator assigned
the issue to the factory alone. In company mode, that assignment itself can approve the start, including one ordered
from the dashboard. An unreadable mode requires another source of approval.
The conformance test requires each named reader to use its row. It limits mode calls and account-kind checks in each
module and requires direct calls through an unrenamed predicate import or the imported module namespace.

### Wired switches

| Switch | Kind | Reader | personal | company |
| --- | --- | --- | --- | --- |
| `FACTORY_SELF_IMPROVE_OBSERVE` | default | `loops/self_improve_cycle.py` | unset: the monitor observes | unset: on |
| `FACTORY_SELF_IMPROVE_FILE` | default | `loop/self_improve/actions.py` | `off`: a finding that would open a ticket reaches the owner instead | unset: on |
| `FACTORY_SELF_IMPROVE_ACT` | default | `core/models/ticket_start_record.py` | `off`: a repair it filed asks for its start like any ticket; a finding its own loops raised is only recorded | unset: on |
| `FACTORY_SLACK_OWNER_DM_ONLY` | floor | `core/backend_registry.py` | `on`: every Slack bot of the process speaks and listens only in its owner's DM | unset: the overlay's own scope profile |
| `FACTORY_AUTO_TICKETS` | default | `auto_tickets.py` | unset: every source may | unset: every source may |
| `FACTORY_PERSONAL_ACTIONS` | default | `personal_actions.py` | `own_mr_replies,post_evidence,ticket_note,colleague_pr_review,colleague_approve,own_mr_merge,review_publish_live,review_request_post,review_request_resume_post`: the risky actions the instance may take | unset: every action but `merge_without_e2e`, so the merge runs the e2e judgement |
| `FACTORY_DISABLED_LOOPS` | default | `boot/boot_converge.py` | `arch_review,backlog_sweep,docs_refresh,dogfood,dream,evals,news,smoke_short`: the loops that start agent runs about teatree itself on their own schedule | unset: every loop runs as its preset says |

`FACTORY_DISABLED_LOOPS` is a comma list of loops the deploy holds off, or `none`. Init applies it on every run. A loop
it holds is the instance's configuration and no order of a person, so no card asks whether it still stands.

`FACTORY_AUTO_TICKETS` is a comma list of the loops that may open a ticket row no person named: `followup_sync`,
`intake`, `own_mr`, `reviewer`, `correction`, `docs_refresh`, `directive` and `renovate`, or `none`, or `all` (every
source, as unset). A name that is none of these stops the asker. A refusal only stops a new row: one that already exists, or whose merge request a
ticket delivers, is served as before, and an admin's own message naming an issue starts it whatever is listed.

`FACTORY_PERSONAL_ACTIONS` is a comma list of risky actions (`personal_actions.RiskyAction`); `none` lists no action
and a name outside the list stops the asker. It is the ceiling of every preset: `colleague_action_allowed` asks it
first, so neither a preset nor a preset that cannot be read allows an action the list leaves out, and a preset that
allows every action (`*`) is refused while a list is in force, at the switch and at worker start. The shipped presets
are seeded to fit: where a list is in force, `present` allows the listed actions instead of `*`, and
`t3 loop preset apply-shipped present` gives a stored one the same list. Only `*` lifts the
hold on posts in the owner's name, so under a list that hold stays. Some names are asked only where the action runs:
`solo_merge` (a merge with GitLab's own rules alone, the instance's own repository included), `colleague_approve`,
`review_publish_live` and `merge_without_e2e`.

`FACTORY_PERSONAL_ACTIONS=all` is how an instance chooses to allow every action, in `personal` too: no list is in
force, so every name above is allowed, `solo_merge` and `merge_without_e2e` included, and a preset that allows every
action (`*`) is accepted.

With the company default, a readable change can open its merge request before E2E evidence is posted. A runtime
frontend change still needs E2E evidence or a recorded exemption before review is requested. The merge waits for
the evidence it requires. If the diff cannot be read, the merge request opens with evidence pending and its review
request waits.

What a personal instance does towards colleagues, with the list in force:

- Merges (`approvals/admin_merge_approval.py`, the one merge chokepoint): nothing merges unless `own_mr_merge` is
  listed. Without `solo_merge`, every repository follows one rule: the merge request is the owner's (their forge login,
  the registry's single admin or its merge pool's holder; their recorded order naming it stands in for authorship and
  approval), someone GitLab's approvals list at the current head approved it once GitLab's own rules are met (not the
  owner, the author, a declared factory login or a bot account; no registry row is needed), no thread is open, the
  required checks are green, the repository is not another team's (an undeclared one counts as another team's), it is no pin or
  release request (`pin_release_branch_prefixes`) and no release bot's, and the owner has not held it off with a
  never-start. On GitHub the same rule reads the pull request: its author is the owner's GitHub login in the registry
  or a login the factory declares on github.com (any other needs the owner's order); an approving review of the head itself by
  someone who can write the repository (owner, member or collaborator), not the owner, the author, a declared factory
  login or a bot, counts once GitHub decides the reviews are in or they reach the count the branch requires; no
  unresolved review thread; and no outstanding change request, which even the owner's order does not override. A review
  decision or a required count that cannot be read refuses. The merge goes out under the instance's own login, which is the owner's, so no
  forge writer is needed: on GitHub through the one guarded write, which lets out only the merge the gate decided, bound
  to its head; a project that merges through a merge train is joined as the factory's own merge requests are. A GitHub
  base branch that merges through a queue is joined the same way (`backends/github/merge_queue.py`): the join binds the
  gated head and the scanned title and description, an entry the queue holds is not enqueued twice, one the queue
  cannot merge or removed at this head is refused until a new head, and the write guard lets out only that join. Only the owner's own
  merge requests are listed; there is no bot or Renovate lane. Unless `merge_without_e2e` is listed, the e2e gate is
  evaluated at the merge chokepoint, and a repository it covers does not merge with no ticket.
- Reviews: a colleague merge request is reviewed when the owner is asked (reviewer or assignee, a review bot's
  hand-over, their own message, or a message naming them) and when the review channel posts it; a first review only for a
  change pushed in the last 14 days (`pickup_window.py`) and still untouched by a person (a reaction or reply on its
  post, a note or an approval; a bot's does not count), and a new head of a reviewed one is reviewed again. Another team's
  repository and a bot's merge request are reviewed like any other; a pin or release request and a Renovate merge
  request are not: every route reads the source branch from the forge through `core/review/review_exclusion.py`, and
  one it could not read waits. A repository is reviewed only where its `repos.repositories` row grants `review`; a
  repository missing from the list is read only. A repository reviewed and approved but never pushed to is listed with
  `read`, `review`, `comment` and `approve` alone. A link or merge request refused for want of that grant is skipped
  with a warning naming the row and action to add (`loop/scanners/repository_scope.py`). Its place on
  `send_proxy_allowlist` still decides whether the review can be posted. The findings are posted only when `review_publish_live` is
  listed; otherwise they are held and sent to the owner. A finding with wording that names the machinery or an
  attribution footer is returned to the review run to say it plainly; a name joined into a larger one inside a code
  span, or inside a path the reviewed repository's default branch holds, names code and passes. A review text that
  describes a security issue or carries a credential's value is held whole and sent to the owner
  (`core/review/outbound_wording.py`, asked
  in `route_forge_write`), alike on every instance; naming a token, secret, password or key in code is ordinary review
  wording. A review that could not read the pipeline is approved once the approval step reads it green at the reviewed
  head with the owner's own access; a running pipeline waits and a failed one approves nothing. The instance approves as the owner only when `colleague_approve` is listed (`personal` lists it), only
  after a review with no blocking finding, whoever reacted, reviewed or approved after the review started. With no forge
  writer, a personal instance sends that one approval with its own login, the owner's: the write guard lets out only
  the approval the review gate marked, at its head (`approvals/own_login_approval.py`).
- Review requests: none is posted, resumed or asked again for a merge request the owner holds off with a never-start;
  the owner's own merge requests are asked for whatever their age, a draft excepted; each one left alone is reported
  with its reason. A repository the table leaves to the factory's own review is asked for
  in the declared review channel, as a colleague approves every change.

A repository the `repos` row marks closed takes no write from the factory in either mode
(`config/closed_projects.py`); the merge chokepoint asks it right after the action list, so a closed project takes no
merge whatever the list says.

Whose account signs the commits a push adds to the instance's own forge namespace, the one the derived forge
identities list as a bot's, comes from the mode (`deployment_mode.commit_account`): in `personal` the person's, as
the stored `factory_commit_identity` names them, and in `company` the bot's login as the name, with an address on any
domain whose local part is the login, alone or after a numeric `<id>+`.
`core/push/factory_commit_identity.py`'s `own_namespace_signer` hands that identity to `hooks/bot_push_gate.py`,
which refuses a commit whose author or committer name and address are not it. A `personal` instance whose stored
identity is empty, cannot be read or does not parse refuses every commit there.

The self-improve monitor does three things, each with its own switch. Observing is the unattended chain: its
detectors read the factory's state and record each finding; `off` queues no row, and a row queued before ends its
chain. Filing opens a fix ticket in the factory's database for a finding that climbs to the ticket rung; with filing
off that finding goes to the owner through the existing owner alert instead, and no ticket is opened. Acting starts
a ticket the monitor filed without a start card, one at a time, and the row of an obligation the factory's own loops
raised; with acting off the monitor's ticket waits for an admin's yes on its card and the loops' row is only recorded. The box probe asks the observing switch's own predicate.

`FACTORY_AUTOMATIC_ISSUES` is one plain setting, the same in both modes and not a row of the mode: the factory opens
a forge issue nobody asked for only where it is `on`; unset, or any other value, is off. The owner or an installation
switches it on. It covers every forge issue the factory opens with nobody asking for that item: the follow-up issue
that tracks the non-blocking points of a review on its own merge request, the smoke run filed for each new running
version, and the fix tickets a merged smoke run files. With it off, each of them stays quiet: the review points on
the owner's own merge request go back to coding in a fix round there (the owner merge pass) and their threads resolve
once it is pushed, no smoke run starts on its own, and no fix ticket is filed. The forge write guard refuses any other
new issue nobody asked for and names the switch. Who asked comes from the factory's own records, never from facts a
process can set for itself (`core/issue_writes/issue_origin.py`): a work item asks when the worker recorded an admin as
the asker of the message it comes from; the forge issue tool asks for a signed-in person, in either mode, for the owner
the launcher names over stdio (`FACTORY_STDIO_PERSON`, in `personal`), and for a run
only when the run bridge's own record of the run's grant names a task an admin asked (in `personal`, only the
coordinator's run asks)
for; a command (`ticket create-sub`, `smoke start`) asks only outside every deployed role, when the start approval's
operator check recognises an admin at a terminal, which it refuses while a process above it of the same owner carries a
run, or while a status, or the environment of a process of the same owner, cannot be read (processes of other owners are
passed over up to pid 1 or the pid-namespace edge), and inside a deployed role only as the owner's own launch: started
from outside the pod's process namespace (as `kubectl exec` starts it) with no automation name, on a workload whose
`mcp_stdio_person` hook names the owner (`personal` with `FACTORY_STDIO_PERSON=admin`, `core/operator_auth/owner_launch.py`); the
ask an admin chooses on a stuck smoke run's card asks. Anything
else follows the switch. A process that leaves its tree and builds a clean terminal in the person's own login is not
told apart, so outside run pods the quiet of `personal` is a default rather than a boundary; a personal instance runs
its agents in run pods (every role refuses to start `personal` without them), which reach the forge only through the
bridge. An issue a person asked for always opens, whatever the
setting says.

The wired switches table names the owning module for each switch. The mode shows read-only in three places. The
entrypoint `check` prints the mode and each switch with its source (`set`, `mode` or `default`). The box probe row
`deployment_mode` adds the database's posture (the active preset,
how many loops it admits, whether a messaging transport is configured) and is red when the forge bot entry cannot be
read. It does not judge whose identity a token holds: any token works in either mode.
The settings page lists the same values in its readouts. To change the mode, follow the order above: the record
first, then the setting.

### The Slack owner-DM pin

`FACTORY_SLACK_OWNER_DM_ONLY` is a floor: it is on in `personal` whatever it says; in `company` a set value other
than `off` turns it on (`0` included). Its one reader is
`core/backend_registry.py` (`slack_owner_dm_only_pinned`, `resolve_slack_owner_dm_only`); a deployment mode it cannot
read counts as pinned. Under the pin:

- The loader builds every Slack bot of the process `dm_only`, whatever `slack_scope_profile` says or leaves unset. An
  overlays registry that stores `full` outright is a conflict: no Slack backend is built and the error is logged.
- The bot token writes only into the owner's own DM, opens a DM only with the owner, registers no operator DM and
  reads only the lookups in `READ_METHODS`. The person's own token reads in the channels the bot is not in, and its
  posts go on to the on-behalf gate, which decides whether one leaves in the person's name; it never joins, invites
  into or creates a channel. Under the pin the review request and its resume post are asked in the person's own name,
  and the dedup read of the request uses that same token; every other colleague post is the bot's while the person's
  voice is held.
- The listener, the catch-up and the answer cycle keep only the configured owner's input in the configured owner DM,
  before any queue write, dedup memo, drop report or wake; a dropped input leaves a count in the log. A backend that is
  missing, `noop` or full keeps nothing.
- The Slack setup commands join no review channel and build their bot `dm_only`.
- A review channel's history is read with the person's own token, since the bot sits in no channel; the read writes
  nothing there.
- The forge writer's own log line, which goes to a shipped log channel with its own secret, is posted nowhere.
- The `deployment_mode` probe row is red when the overlay uses Slack but the registry stores `full`, or the owner's
  `slack_user_id` or `slack_dm_channel_id` is unset (the bot would admit nobody).

Without the pin nothing here changes for a company install: a `dm_only` bot still reaches its owner and the
registered operators, writes only DM methods, never joins a channel with the person's token, sends its posts through the
on-behalf gate and reads only `READ_METHODS`; a
full bot is unrestricted; and the listener keeps every input without building a backend to judge it. Every Slack send
with text in `backends/slack`
passes the admin post contract (`core/owner_dm/admin_post_contract.py`) before the transport; the forge writer's
own poster does not, because its lines name items by number. A profile change reaches a running listener only after a
restart.

`personal` is stealth: nothing a colleague sees names a factory. A deployment mode that cannot be read counts as
`personal` here too. `visibility.py` holds the one predicate (`stealth()`, every mode but a readable `company`) and is
the one home of every factory name a forge shows. Stealth hides the factory from other people, not from the instance's
own person: a write that names its repository asks `stealth(project)`, which is off when the forge shows that
repository to the person alone, that is a private project shared with no group whose only member, inherited ones
included, is the account the instance's forge token signs in as; another admin of the instance is someone else. The
forge answers through the reader the backends app registers, one per forge, picked by the forge serving the repository
(`core/forge_host_factory.py`; GitLab where none is known): on GitLab (`backends/gitlab/project_audience.py`) a stealthy
answer is kept per process for two minutes, and one that lifts stealth is read again at each write; on GitHub
(`backends/github/project_audience.py`) the repository must be private, owned by a person, and list as its only
collaborator the login the instance's GitHub token signs in as. Any read failure, another host, another port or another
forge keeps stealth on. The GitLab exemption needs GitLab 17.0 or later, where a project's inherited member
list also names the members of the groups it is shared with. A write that names no repository keeps the instance-wide
answer. In stealth:

- No instance label is written, the presence sync reads and writes nothing, the write rules refuse a label in the
  instance or smoke scope outside a repository the person alone sees, and an unlabelled merge request or issue is
  this instance's: a personal instance is its person's only one.
- The factory's branches are `dev/<number>-<kind>-<slug>` instead of `factory/…`, and the forge writer's push rules
  hold it to that namespace instead. A forge-side push rule that asks for `factory/` refuses them.
- Intake pushes no claim ref: the instance's own `ImplementedIssueMarker` row, claimed atomically, is the claim, so
  the ship fence and the heartbeat have no ref to read.
- No merge-gates status note outside a repository the person alone sees, and no intake waiting note or intake
  refusal comment, is written; the owner's cards are
  unchanged. A merge request description carries no local-gates block and no line on how it was opened, the
  self-review note does not say where left-out findings are kept, and an issue's closing text names no factory
  outside a repository the person alone sees.
- A hidden marker in a note or description carries a bare name (`e2e-data`, `hygiene`, `self-review`) instead of
  one that names the tool; every reader accepts the marker as either mode writes it, so a note written before a mode change is still read.
- With no forge writer (`forge_writer/venue.py`), a merge request is opened and edited directly under the person's own credential the
  identity ladder checked, whatever login the instance's client holds (`forge_writes/person_lane.py`); a sender fixed
  to another login, or one that does not say which login it sends under, is refused with nothing sent, and a product
  repository's merge request is still held for a push.
- The smoke test files its issues only in a repository the person alone sees. Its factory repository may be on either
  forge: it is read, filed in and followed on the forge that serves it, and after the merge its ci row reads that
  forge's checks (GitLab's head pipeline, GitHub's required checks at the head, judged as the merge judges them).

Token kind is not the mode. In either mode the bot rung of the identity ladder, the GitHub App and the Notion
integration token are used when they are configured. A Notion write with no integration token goes out under the token
the admin the instance acts for (its only admin, else the one who holds the merge pool) plugged on their own secrets
page; with neither it is refused before any call.

### Designed rows

What the mode implies for settings that no code reads from the mode. Each is an instance value a personal setup
sets itself; a conformance test checks that each named home still holds its setting.

| Concern | Setting | Home | personal | company |
| --- | --- | --- | --- | --- |
| Slack bot scope | `slack_scope_profile` | `core/backend_registry.py` | `dm_only`, forced by the pin | `full` |
| Slack user token | `user_token_ref` | `core/overlay.py` | the person's own token, for reading | unset |
| Slack bot and app tokens | `slack_token_ref` | `core/messaging_tokens.py` | the instance's own bot, in the person's DM | the factory app |
| Forge bot account | `FACTORY_BOT_ENTRY` | `forge_identity/entries.py` | the person's own token, or a bot account the person configures | the group service account |
| Approvals and merges | `_PERSON_ONLY` | `forge_identity/ladder.py` | the person | a person; the bot never approves |
| Commit identity | `factory_commit_identity` | `core/push/factory_commit_identity.py` | the person's name and email | the bot's |
| Instance label | `factory_instance_name` | `ticket_intake/factory_instance.py` | any: none is written | set |
| Branch prefix | `repos` row `instance.branch_prefix`, else the mode | `config/branch_namespace.py` | `dev/` | `factory/` |
| Agent placement | `FACTORY_ROLE` | `deploy_roles.py` | a run pod per run, on a single node | a run pod per run |
| Large phases | `FACTORY_LARGE_RUN_PHASES` | `agent_sandbox/demand.py` | Phases that request larger pods | Same |
| Secrets source | `FACTORY_SECRET_DIR` | `utils/mounted_secrets.py` | files placed by hand | Secret Manager, synced to files |
| Metadata guard | `FACTORY_METADATA_GUARD` | `secret_store/factory_secrets.py` | `off` on a host with no metadata server | required |
| MCP proxy audience | `FACTORY_MCP_IAP_AUDIENCE` | `mcp/iap.py` | unset | the proxy's audience, when the proxy signs people in |
| MCP sign-in provider | `FACTORY_MCP_OIDC_ISSUER` | `mcp/oidc.py` | the person's own provider, or unset with no HTTP server | the provider, when it signs people in |
| Forge events | `gitlab_events_subscription` | `config/settings_loop_owned.py` | empty: polling | a subscription |
| Admin cards | `admin_card_channel` | `config/registries.py` | the person's DM with the bot | the admin channel |
| Forge write log | `FACTORY_FORGE_WRITER_LOG_CHANNEL_ID` | `forge_writer/slack_log.py` | unset: nothing posted | the log channel |
| Kubernetes | `KUBERNETES_SERVICE_HOST` | `deploy_roles.py` | set by the single-node cluster | set by the cluster |
| Prices | `cost_model_prices` | `config/registries.py` | the shipped table | the shipped table |

### Owner-only posture

`personal` with the instance's own values is the owner-only posture: the coordinator, which runs in every mode whose preset admits its `inbox` loop (under `token-outage` it is let through and the model guard holds it), a
self-improve monitor that observes and reports to the owner but files and starts nothing, no issue nobody asked
for (`FACTORY_AUTOMATIC_ISSUES` off), and every loop the person does not run in `FACTORY_DISABLED_LOOPS`, which already
holds off the ones that would start agent runs about teatree itself. A ticket then starts only
through the start gate, an admin's yes (`core/models/ticket_start_record.py`). What still
acts with no order: the drain claims a pending task (only tasks created after a start), init records a card once
per release when a critical workflow whose loops run is red (one whose loops are held is only recorded), the credential health probes run, a preset change sends one DM line,
and the worker restarts the coordinator when it ends.

### Running a personal instance

The instance keeps its own kustomization outside this repository and sets the mode and each switch explicitly, so
the mode only fills gaps and a lost variable is seen on the probe:

```yaml
configMapGenerator:
  - name: factory-config
    behavior: merge
    literals:
      - FACTORY_DEPLOYMENT_MODE=personal
      - FACTORY_SELF_IMPROVE_OBSERVE=on
      - FACTORY_SELF_IMPROVE_FILE=off
      - FACTORY_SELF_IMPROVE_ACT=off
      - FACTORY_SLACK_OWNER_DM_ONLY=on
      - FACTORY_AUTO_TICKETS=<the loops that may open a ticket, or none>
      - FACTORY_DISABLED_LOOPS=<every loop the person does not run, in place of the mode's own list>
```

A person who reads with their own tokens from their own machine also sets `FACTORY_STDIO_PERSON=admin` on the admin
container only, and their launcher adds `--as-owner` to `t3 mcp serve` ([plugins](../plugins.md)).

- Build on `single-node`, or on `base` with single-node's replacement: every agent runs in a run pod there, and the
  worker mounts people's own Secrets.
- Give the person's own forge token as the instance's ([the deploy guide](../deploy.md#secrets)) and register the
  person as an operator: writes go out under the person's own login, and a review can tell it from a colleague's.
- The durable rest is `FACTORY_DISABLED_LOOPS`. Init re-applies it on every run, together with the preset edits and
  `messaging_backend=slack` whenever a bot token is stored (`boot/boot_converge.py`), so a resting preset or a
  `noop` backend in the database does not last. The worker pool is all-or-nothing (`loops/worker.py`): a preset that
  admits any loop starts every chain, so the quiet comes from the switches and the disabled loops.
- Provision the bot `dm_only` (`slack-provision --dm-only`) and set the owner's `slack_user_id` and
  `slack_dm_channel_id`: a bot provisioned `full` writes `slack_scope_profile=full` into the registry, which the pin
  refuses, and a bot with no owner ids hears nobody. The probe row names both.
- One Socket Mode listener per Slack app token, and a personal instance uses its own Slack app. Dismiss the open
  cards before the first start: the card mirror posts every open card at once.
- A colleague review needs an open merge request (`core/models/ticket_external_review.py`).
- A chat is optional: without one the loops run, the owner's cards and the conversation with the coordinator are on the
  dashboard, and nobody needs a Slack id.
- Repository hooks run only in a run pod (the privileged roles run git with an empty, read-only hooks directory), so
  an instance that works on repositories with pre-push hooks runs its agents in run pods. The worker's own jobs (a
  commit's, a merge's or a push's hooks, the quality tools below) take run pods from
  a separate set of leases sized by the same measured decision. When that count is above 1, jobs other
  than hooks hold at most all of it but one, so one run pod is always left for hooks (`agent_sandbox/placement.py`);
  with 1, every job queues behind every other. The lease records whether the job is a hook, so shrinking
  the count preserves the reservation. Every live lease counts until it ends, even above the new allowance.
- The coordinator runs in every mode whose preset admits its `inbox` loop (under `token-outage` the model guard holds it instead), and where runs go to pods it has one run place of its own
  (`SeatPool.COORDINATOR`, one per admin coordinating seat, `ADMIN_COORDINATING_SEATS`): no ticket run or job takes
  it. It sits outside the shared count. A colleague's coordinating conversation
  takes an ordinary run.
- A run place that frees goes first to a review of a merge request (a reviewer ticket's review, the owner's own merge
  requests included) that the loop lane has admitted and that has not started yet: any other task run takes only the
  places those reviews leave, and a review or a conversation never waits behind one (`SlotSeats.promise`,
  `RunPool.can_claim`). Expedited work takes precedence over ordinary work even after the count drops. A task whose admission expires holds no place back.
- Each registered loop duty has one run place of its own (`SeatPool.LOOP`, one lease per `LOOP_RUN_DUTIES` entry),
  taken by its periodic task and by the loop's direct model turns: no ticket run or job takes it, it sits outside
  the shared count, and a loop run never takes a work place. Worker status and the dashboard capacity band show
  the work, loop and coordinator places apart.
- A run whose phase is one `FACTORY_LARGE_RUN_PHASES` names takes a large pod (`SeatPool.LARGE`)
  within the shared measured count. Its pod takes the size the run template's
  `teatree/large-run-cpu`, `teatree/large-run-memory` and `teatree/large-run-ephemeral-storage` annotations declare,
  with memory reserved in full and the default disk request (`agent_sandbox/job_placement.py`). Expedited work
  goes first for the next place of either size. From three places on, one is held for it.
- A quality tool asked for in a privileged role (`t3 tool verify-gates`, `t3 tool push-gate --run`,
  `t3 tool review-evidence`, `t3 tool revert-sweep`, `t3 mutation run`, `t3 teatree mutant_table measure`) runs as one
  of those jobs: the role names the tool and the checkout's commit, the run pod runs the image's own `t3` there, and
  only a pass bound to that clean commit exits 0 (`core/quality_job_route.py`, `agent_sandbox/quality_jobs.py`). A
  project whose overlay declares a database import, services or containers is refused before any job, since a
  quality job gets neither in a run pod. A long tool holds its run pod for its whole run (up to two hours for a revert sweep).
- A copy or test database never shares the live agent home: ignoring a ticket queues its worktree teardown
  (`core/models/ticket_state_sets.py`). Park a ticket with ignore only after its branch is pushed.

## Reference detail

### One control DB, one data directory per worktree {#detail-bef88b9db266}

- **One control DB, one data directory per worktree** (the control DB is the PostgreSQL database `FACTORY_CONTROL_DB_URL` names, and no agent run is given that variable; worktree-aware code auto-isolates onto a per-worktree data directory under `teatree.paths.auto_isolated_worktrees_dir` = `~/.local/share/teatree-worktrees/<slug>/`, the `<slug>` deterministic from the checkout path via `teatree.paths.isolated_slug`). `t3 <overlay> workspace clean-all` reaps the orphan dirs under that root — those no LIVE CHECKOUT owns — while keeping any dir holding a `.git` checkout (the data-loss guard). Ownership is one answer fed by three evidence sources, with the **filesystem** as the primary one: every directory carrying a `.git` under the scanned roots, UNION every checkout `git worktree list` reports across the discoverable clones, UNION the `Worktree` rows — plus each dir's own `owner-checkout.path` stamp, which inverts the one-way slug hash so liveness is proven rather than inferred. The slug is `sha256(checkout_path)`, so "does this path exist on disk" is the question itself and a registry-derived answer is only a proxy for it: asking registries first made coverage depend on which clones happened to be discoverable, and a clone that is never a candidate produces no gap, so its checkouts' absence was indistinguishable from death. That only holds while the scan reports everything it did NOT cover, so anything it skips is a gap: it walks THROUGH symlinked dirs (deduplicating recursion on the resolved path, so a loop terminates) and reports rather than truncates at its runaway depth cap — skipping both silently left `complete` true while live checkouts were missing from the keep-set, which is exactly the evidence a deletion rests on. Every source contributes gaps and a gap fails CLOSED for every dir whose own stamp cannot prove it dead — it is kept and the gap reported, never a deletion on partial evidence. A stamp proves death only where this venue sees the owner's physical place: `IsolatedEnvDir.stamp_owner` also records `owner-checkout.location` (`teatree.mount_identity.physical_location` — the mount table's device plus the path inside that filesystem, boot-scoped for anonymous devices), and an owner counts as gone only when it is absent here AND this venue resolves its path to that same location. That is what lets a gap elsewhere stop vetoing such a dir: the container's own home otherwise reads a host-only checkout as absent. A stamp predating the location record, or naming another venue's location, is missing evidence and kept; each pass upgrades the stamps of the live owners it discovers. A reclaimable dir is released rather than removed wholesale: its `unshipped-work/` salvage and stamps survive, stamps are deleted last so a failure leaves the dir judgeable, the factory's own unlistable handoff dirs are opened first, a symlinked entry is never followed, and one failing dir is reported without aborting the pass. Besides `clean-all`, the artifact sweep runs this reaper unattended. A dir modified at or after the instant the keep-set was computed is likewise kept: the box provisions continuously, so a snapshot-then-delete loop would otherwise reap a dir minted mid-pass. Canonical data-dir resolution trusts a Git source root only when its absolute path equals the existing `FACTORY_CLONE_DIR` registration. A commit, packed ref, forged Git directory, full review clone or nested extract establishes no identity; Git ref storage is irrelevant. Same-generation sealed images, private XDG homes and worktree isolation retain their existing contracts.

### Analyze-then-wipe done-worktree reaper {#detail-2617b38fa68d}

- **Analyze-then-wipe done-worktree reaper** (`teatree.core.worktree.worktree_done`, surfaced by `workspace clean-all` / `clean-merged`) — a worktree is auto-wiped ONLY when its ticket is FSM-done (`MERGED`/`DELIVERED`/`IGNORED`, or a forge squash-merge) AND every unpushed commit and uncommitted change is PROVEN content-redundant against `origin/main` (`teatree.core.worktree.branch_classification.branch_redundancy` — a FIVE-rung ladder, first match wins: patch-id `git cherry` zero, synthetic-squash `commit-tree` tree-delta capture, `branch --merged`, the path-independent blob probe `branch_content_landed_on_base` (the refactor case, where the base took the branch's exact bytes at another path), and above them the one non-git rung — the forge's merge record at EXACTLY the current tip (`forge_merged_tip_captured`), the only instrument that survives a squash whose content the base later evolved past. A landed verdict is VETOED while the forge reports an open PR (`open-pr-veto`). A bare forge merged-PR signal alone never authorizes deletion (post-merge work is kept). There is **no recovery snapshot**: unproven work is kept, never destroyed. A PURE GHOST row — checkout dir absent, `refs/heads/<slug>` proven absent (not merely unreadable) in the row's stored clone or the single clone a name scan finds, and no surviving `git worktree` registration — is RELEASED by `workspace doctor --fix` rather than kept: it holds no bytes, so every probe below fails closed and the row would otherwise pin its `db_name` forever, shielding a leaked per-worktree database from the orphan-DB reaper. `broken_checkout.is_pure_ghost` is that predicate; it refuses a name scan that matches several clones and answers False on any git error. The automatic `clean-all` sweep never releases a ghost row. Done-detection judges the CHECKED-OUT branch, not the DB slug the two can drift apart on, so a landed slug can no longer report a live in-flight checkout as done. The ladder runs ONCE per row and its forge probes are memoised per pass. Every per-row call is exception-isolated, so one raising row yields an `error` outcome instead of aborting the sweep. Two fail-safe pre-gates run ahead of done-detection — a **liveness guard** (`cleanup_liveness`: live `Session` / active `Task` / process CWD / git `index.lock` / recent HEAD commit ⇒ skip-and-report) and an **ownership guard** (`cleanup_ownership`: the overlay's `repo_fix_mode` + the resolved `user_identity_aliases`: a colleague-authored branch on a repo answered `report` is excluded up front; a no-op for a repo answered `fix`). Everything NOT auto-deleted is surfaced as a machine-readable **structured EMIT** record (`workspace emit` → JSON array, schema in `cleanup_emit`: path/branch/kind/`unique_commit_shas`/`uncommitted_paths`/`merged_with_post_merge_work`/`content_verified`/`verdict_source`/`credential_scan`/liveness/`last_commit_date`/owner) for a separate judgment skill to route. That array is the UNION of two source sets: the `Worktree` ledger, plus the linked checkouts no row tracks (a dispatched agent's bare `git worktree add`), which reach it as `kind: orphan-worktree` (`teatree.core.worktree.orphan_emit`, over the discovery and unique-work test the raw-orphan reaper shares in `teatree.core.cleanup.orphan_checkouts`) — so the surface that REPORTS stranded work cannot name a different population from the pass that refuses to reap it. Only WORK-BEARING orphans are emitted; a clean one is recoverable from its remote, so reporting it would drown the signal. The record carries the verdict's PROVENANCE, not just its answer: an empty `unique_commit_shas` alone cannot tell "proven to hold nothing unique" from "no probe could run", and only the first may be deleted. `content_verified` is `false` for every verdict nothing proved and `verdict_source` names the deciding layer (`cherry-zero-unique`/`synthetic-squash`/`branch-merged`/`content-landed`/`forge-merged-tip`/`not-redundant`/`open-pr-veto`) or the reason none could (`inconclusive`/`clone-unresolvable`/`uncommitted-work`); the skill routes an unverified record to KEEP. The record also carries the WORKING TREE's delta (`uncommitted_paths`, from `working_tree_dirt`), because a checkout whose entire work is staged-but-uncommitted has no commits for any probe to speak for while holding content on no ref: `CleanupEmitRecord.to_dict` forces such a record `content_verified: false` with `verdict_source: uncommitted-work`, so the KEEP branch that produced it and the record it hands the skill can no longer disagree. Its upstream cause is closed too — `clone_paths.resolve_clone_path` returns a stored `extra['clone_path']` only while `probe_checkout` confirms it is still a checkout, otherwise falling through to a fresh `find_clone_path` scan, and `workspace doctor` reports the `StaleClonePath` drift that `--fix` repairs. The **salvage primitive** (`workspace salvage`, `cleanup_salvage`) captures an emitted item's credential-free unique content onto a fresh branch + PR, verifies the forge has it, then deletes the source ONLY after a verified landing — a failed push/open/verify leaves the source intact. Every decision-bearing git probe in the reaper/salvage/stash paths runs `git.run_strict` (raises on failure) and routes an inconclusive probe to the conservative KEEP outcome: the orphaned-stash reaper (`drop_orphaned_stashes`) keeps a stash whenever the upstream-capture probe (`_workspace.stash._branch_captured_upstream`) fails or its `git cherry` produced no comparison lines (a stash ref is a merge commit `git cherry` omits — an empty result is "nothing compared", never "captured"), and `cleanup_salvage._unique_content_texts` refuses to salvage a `require_banned_clean` item whose content is unreadable, so an unscanned blob is never pushed to a public PR

### One canonical answer to "is this branch landed?" {#detail-55bd0c4e9708}

- **One canonical answer to "is this branch landed?"** — `t3 <overlay> workspace branch-verdict <branch>…` (`teatree.core.worktree.branch_verdict.branch_verdict_report`) is the read-only serialization of `branch_redundancy` for an ARBITRARY local branch, PR-backed or not. It closes the gap that `landscape` cannot fill — its `has_unpushed` comes from `commits_absent_from_all_remotes`, which is sha-based and, per its own docstring, not empty for a squash-merge (deliberately fail-OPEN, because intake asks "might something be in flight?", not "is it landed?") — and that `emit` fills only by ABSENCE. The payload carries `redundant` + `source` alongside `forge_merged`, `merged_with_post_merge_work` and `unique_shas` TOGETHER, so the forge signal is never readable on its own as "safe to delete post-merge work". A fourth field, `content_present_on_target`, is the one layer the module adds of its own: `git cherry` reads a patch's PRIOR appearance on the target and a REVERT there does not erase it, so `git merge-tree --write-tree` asks the present-tense question instead. `ShipExecutor`'s duplicate-PR refusal consumes the AND of both (`branch_is_landed`) instead of the ancestor-only `git.branch_merged`, which a squash-merge defeats — so a squash-merged branch is refused, a reverted one ships, and presence runs first as a pure-git short-circuit so the ordinary unlanded branch pays no forge probe. Two enforcement halves keep the primitives from being re-derived: the WARN-only PreToolUse advisory `handle_warn_merged_detection_probe` (a hand-rolled `git cherry` / `branch --merged` / `merge-base --is-ancestor` / `log --not` against a DEFAULT-branch-shaped target earns one stderr line naming this command; never a deny, because the same command is a legitimate mid-rebase read — advisory even when an escape marker appears), and the AST ratchet `tests/conformance/test_merged_detection_single_home.py`, which pins every `src/` call site to the canonical home or an allow-listed non-landed-ness use.

### Load-bearing pins: claude-agent-sdk is an EXACT pin (not a floor) because tests/test_claude_cli_pin.py derives the eval/test image's claude CLI generation from  {#detail-179ec4782724}

Load-bearing pins: `claude-agent-sdk` is an EXACT pin (not a floor) because `tests/test_claude_cli_pin.py` derives the eval/test image's `claude` CLI generation from that exact version — the generation the wheel BUNDLES and actually executes — and reds on a bump until it is re-derived from the new wheel; both tiers are additionally held at or above `_CATALOG_CLI_FLOOR`, the highest `MODEL_MINIMUM_CLI_VERSIONS` entry across `tier_models` — the oldest CLI the API accepts for every tier model — because every other assertion there compares the pins only to EACH OTHER. A second guard in that file holds the wheel's BUNDLED CLI — the binary the SDK’s bundled CLI locator actually execs — at or above that same floor, the gap that once took planning down factory-wide while every string-comparing lane stayed green. It resolves against `mcp>=2,<3` with no override — the pinned release declares `mcp>=1.23.0,<3.0.0`, which admits that bound, so the `[tool.uv] override-dependencies` entry that once narrowed `mcp<2.0.0` is now empty (the file and every install site's `--overrides` stay wired for the next entry). The wide bound is safe because the SDK reaches only the low-level `mcp.server.Server` / `mcp.types` surface, never the `mcp.server.mcpserver.MCPServer` surface `teatree.mcp.server` uses; `tests/test_claude_agent_sdk_pin.py::TestTheSdkResolvesUnderTheLockedMcp` re-derives that import set from the installed wheel, reds if any of it stops resolving, and reds if a release re-narrows the bound so the override has to come back. It carries NO Dependabot `ignore` entry: the quarantine that once froze it (a bundled CLI at/after 2.1.204 renders an `AskUserQuestion` call as a markdown chip rather than a `tool_use` block, reddening every scenario matching that tool call) was replaced by the `surface` axis below, which makes those scenarios advisory; `pydantic-ai-slim[anthropic,openai]` is a RUNTIME dep (not dev-only) because `agent_harness=pydantic_ai` is a live headless-dispatch path (the `[anthropic]` extra backs the CLI-free Anthropic Messages-API binding, the `[openai]` extra the OrcaRouter client); `click` is DECLARED (not left transitive through typer/django-typer) and held `<8.5` because 8.5.0's own `Argument(help=...)` overwrites the value `TyperArgument` sets pre-`super`, blanking every typer-declared positional-argument description in `t3 --help` and in the regenerated CLI reference; `croniter` parses the `[teatree.availability].windows` cron expressions (§17.1 invariant 9); `tomlkit` renders the `config_setting export` DB→TOML interchange dump; `django-linear-migrations` records the per-app `max_migration.txt` fork sentinel (§4 migration-fork probe); `gunicorn`/`whitenoise` serve the dashboard; `mcp` backs the MCP server; `pillow` handles image attachments; `coverage`/`asgiref`/`pyyaml` are transitive-critical direct pins; `pydantic-settings` backs the typed settings schema (`teatree.config.schema`); `opentelemetry-sdk` + `opentelemetry-exporter-otlp-proto-http` carry the admission and factory spans (`teatree.core.telemetry.admission`), local sink always on, OTLP optional; `httpx2` is declared because openai 3 and pydantic-ai build their clients on it and `teatree.llm.usage_tee` hooks its response types; `cryptography` supplies the Ed25519 signatures of the forge writer's owner receipts (`teatree.forge_writer.receipt_seal`) and the agent sandbox's trust checks (`teatree.agent_sandbox.trust`); `packaging` supplies the specifier semantics `t3 doctor`'s installed-version skew check needs (`teatree.utils.dep_skew`).

### Keeping dependencies current, and knowing when that failed {#detail-c7a0af0a37f7}

**Keeping dependencies current, and knowing when that failed.** `tests/test_ruff_pin_matches_pre_commit_hook.py` reds on ruff drifting from the `ruff-pre-commit` hook rev. The `uv-audit` job opens with a **canary** (`scripts/ci/audit_canary.py`): a green audit is indistinguishable from a blind one, because nothing reds when the tool reports *nothing* — an empty OSV response, a parser regression, an over-broad allowlist and a renamed flag all look exactly like "no findings". The canary feeds the same tool a pin with permanent advisories and demands one back (`SEEING` / `BLIND` / `UNREADABLE`, exit 0 only on `SEEING`), so the gate's green means the gate ran. A green audit is only as current as the advisory databases it reads. Catching a release the databases have published no range for is version-currency's job. When the gate does find something, a failure-only step runs `t3 tool dependency-audit` (`teatree.quality.dependency_audit`), which annotates each advisory with whether the affected component is reachable from `src/`, since severity alone does not rank them. The verdict is three-valued: `NOT_IMPORTED` is the reassuring answer, so it is reported only when the distribution→import mapping came from installed metadata; a guessed mapping that finds nothing reports `UNKNOWN`. Reachability is a static lower bound over `import` statements, never a proof of deadness.

### What that currency may move on its own {#detail-9ff7210fbe02}

**What that currency may move on its own.** The weekly refresh above (`uv-lock-refresh`) publishes its proposed `uv.lock` and the `lock_delta.py` verdict as job artifacts, so whatever it resolved is what the proposal carries. The gap was a ceiling nothing asserted: widening `django>=6,<6.1` to `<6.2` resolves to the SAME version in isolation — `uv` preserves locked versions — so the diff reads as a no-op, and what it actually authorises is the *next* automated resolve (measured: 6.0.8, the in-series patch, under `<6.1`; 6.1, a new feature series, under `<6.2`). Two surfaces close it. `tests/test_django_version_ceiling.py` pins the floor and the ceiling as constants and additionally refuses a window spanning more than one feature series, naming  — which owns the Django window — as the only place the pin is decided. And `scripts/ci/lock_delta.py` classifies the resolve itself: it diffs the pre-upgrade lockfile against the produced one, ranks each move `downgrade` / `major` / `minor` / `unknown` / `patch`, renders the PR body from what it measured (a body written once at creation described a resolve later reruns replaced), and returns the auto-merge verdict. That verdict is patch-only and fail-closed — a move to an older release, a minor, a major, and a version string it cannot parse all withhold auto-merge and route the PR to the factory's cold review of the diff and tests, which then merges it (a bump is never refused), an unreadable lockfile reds the job rather than opening a PR of unknown provenance, and an empty verdict (a skipped or failed classify step) reads as unsafe by shape. Added and removed transitive packages are reported and never block: the whole-graph resolve churns those routinely and neither is a version boundary. Because a withheld PR waits for that review and the same boundary is still there next Sunday, the refresh reuses an already-open refresh branch instead of stacking one more identical PR every week.

### A seven-day wait before a new release is locked {#detail-0debdbfa4672}

**A seven-day wait before a new release is locked.** `[tool.uv] exclude-newer = "7 days"` makes every resolve — `uv lock`, the weekly refresh, a Dependabot update — lock only releases at least seven days old; `uv.lock` records the window as `exclude-newer-span = "P7D"` under `[options]`. uv reads that value from 0.9.17 on; an older uv drops the whole `[tool.uv]` table and rewrites `uv.lock`, so both `uv-pre-commit` pins (the repo's and the overlay template's) run a uv at least that new, the `uv-lock` hook fails a lock an older uv rewrote, and `tests/test_dependency_cooldown.py` holds the window, the lock's span and the pins together. Dependabot's security updates skip Dependabot's own cooldown, but uv's window still filters the version such an update would lock, so a fix published inside the window is taken through a dated escape. A resolve that moves a package to an older release is `downgrade` in `lock_delta.py` and never self-merges. **Taking a release inside the window.** Trigger: a security advisory or a reviewed routine refresh needs a release younger than seven days; for an advisory, the required `uv-audit` check reds on a fixed release younger than seven days (Dependabot's update cannot resolve it: uv reports the version filtered by `exclude-newer`). Whoever picks up that red check — the factory's red-check lane or the owner — adds, in one PR reviewed like any other, `[tool.uv] exclude-newer-package = { <package> = "<cutoff>" }`, plus one entry for each co-released dependency the fix needs (mcp 2.3.0 also needs mcp-types 2.3.0), then runs `uv lock --upgrade-package <package>` once per escaped package. The cutoff is the newest upload time among ALL files PyPI lists for the escaped release (the sdist and every wheel), rounded UP to the next whole second in UTC `Z` form: uv's cutoff is exclusive, so an exact upload time drops that file from the lock. `python scripts/ci/cooldown_escapes.py --verify-lock` checks each entry against PyPI before the push — every file of the escaped version that the lock's Python can run is in `uv.lock`, and the cutoff is exactly that rounded-up time — and refuses a `false` (it never expires) or a fractional value. The `uv-audit` CI job runs that check on every event (it reads PyPI only while an escape exists) and prints a pointer to this routine whenever pip-audit reds. Once the cutoff plus seven days has passed, the window admits the release by itself: the job's scheduled run then fails on the entry (`--fail-on-expired`, a warning on every other event), and whoever handles it removes it from `pyproject.toml` and relocks, which moves no version.
