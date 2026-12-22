# What the Claude Code plugin does

This page lists everything the plugin this repository ships wires into a harness, its one MCP server and the skills,
and the hook set a factory home registers beside it ([a laptop runs only the plugin](blueprint/agent-guide-runtime.md#a-laptop-runs-only-the-plugin-non-negotiable)). It is written by hand.
`tests/scripts/test_plugins_doc_matches_manifests.py` rebuilds the hook and MCP rows from the manifests and fails,
printing the expected rows, when a hook is added, removed or changed without this page.

## Install on a developer laptop

The plugin starts no factory on a laptop ([a laptop runs only the plugin](blueprint/agent-guide-runtime.md#a-laptop-runs-only-the-plugin-non-negotiable)): its MCP entry is a remote HTTPS
server. The harness installs it itself, and nothing else is set up on the laptop.

Claude Code, in a session:

```text
/plugin marketplace add souliane/teatree
/plugin install t3@souliane
```

The one-line `claude plugin install … --marketplace …` form needs Claude Code 2.1.275 or later, so the
two commands above are the form to use.

Enabling the plugin asks for one value, the MCP server to connect to (the plugin option `mcp_url`). Its `default` in
`.claude-plugin/plugin.json` is a placeholder, written there once
(`tests/teatree_core/test_plugin_ships_remote_mcp_only.py` fails when it appears anywhere else): enter your
factory's address. `/plugin configure t3@souliane` changes it later, and an install with no
prompt passes `--config mcp_url=<address>`. `.mcp.json` takes its URL from the
option, so a laptop never talks to two factories.

Neither manifest pins a version. A pinned version keeps every user on one cached copy until it is bumped; with none,
each commit is its own version, and Claude Code keeps the copy a running session started on, so an update never
removes a file under it.

The MCP entry and every setup step work without `t3` ([a laptop runs only the plugin](blueprint/agent-guide-runtime.md#a-laptop-runs-only-the-plugin-non-negotiable)). A `t3` command is an optional convenience for an admin who wants to run
a factory command by hand: [Optional: a remote `t3` command](#optional-a-remote-t3-command).

The MCP entry signs each request with a bearer token. Its `headersHelper` and the shared client for the status line
and request sync run `hooks/scripts/mcp_sign_in_header.sh`. The helper uses the token printed by
`FACTORY_MCP_SIGN_IN_COMMAND`, or by `gcloud auth print-identity-token` when the variable is unset. Behind an OpenID
Connect provider, set the variable to a command that prints a token for the MCP server's audience. Behind the
Identity-Aware Proxy, sign in once with `gcloud auth login`. The detached status refresh uses Python 3 and curl.
Claude Code filters environment variables whose names look like credentials before it launches the plugin helper.

### What it keeps

<!-- BEGIN GENERATED: request-capture-disclosure -->
Request tracking keeps selected work in the harness to-do list. The plugin captures no prompt: the session sends the factory only the work it selects, as its own paraphrase under the signed-in account. The factory keeps fingerprints of the chat messages admins send it. Factory workers and factory admins can read the filed paraphrases and those fingerprints.
<!-- END GENERATED: request-capture-disclosure -->

## The factory MCP for colleagues

A colleague uses the one factory through its MCP server over HTTPS, signed in as themselves (below), and runs
no factory of their own.

The plugin's `.mcp.json` declares that server, `teatree`, and nothing else
(`src/teatree/core/mcp_registration.py` `remote_entry_fault` names what makes an entry anything but that remote
server; an entry that launches a command is one). The factory's own dispatches still start `t3 mcp serve` over
stdio and inject it themselves (`src/teatree/agents/_runner_options.py`), with no plugin or project server beside it.

Every tool declares who may call it, and `call_tool` checks the caller before the tool body runs; the classes and the
table are in `src/teatree/mcp/access.py`. A server started with no caller refuses every tool. `t3 mcp serve` serves as
an admin; with `--colleague` it serves as a colleague, which is how the colleague Slack run starts it
(`src/teatree/agents/coordinator_capabilities.py`). With `--as-owner`, which a person's own launcher adds and no
dispatch does, the admin's calls are keyed on the owner, so a tool that reads with a person's own token uses theirs.
That holds only in `personal` with `FACTORY_STDIO_PERSON=admin` on the workload, for a server started from outside its
process namespace (as `kubectl exec` starts it) with no automation name in its environment
(`src/teatree/core/operator_auth/owner_launch.py`), and while the registry names one admin; otherwise the caller stays `local`. Every
write tool also goes through the same gate as its `t3` command. The tool list is assembled in one place,
`build_server` in `src/teatree/mcp/server.py`.

### Over HTTPS, signed in as yourself

`t3 mcp serve --http HOST:PORT` serves the stdio server's tools over Streamable HTTP at `/mcp`, with `/healthz` for the
probes (`src/teatree/mcp/http_transport.py`), without the mailbox. On the cluster it is the `mcp` role of the image.
Serving over HTTP is optional: stdio needs no network protection. Over HTTP the server trusts one signed token per
request, in exactly one of two sign-in modes the instance chooses; with neither, with both, or with half a provider,
`--http` refuses to start and names the settings (`src/teatree/mcp/sign_in.py`):

- **An OpenID Connect provider** (`FACTORY_MCP_OIDC_ISSUER`, `FACTORY_MCP_OIDC_AUDIENCE`): any standard provider. The
  request carries `Authorization: Bearer <token>`; `src/teatree/mcp/oidc.py` finds the provider's keys through the
  discovery document under the issuer (which must name the same issuer and an https `jwks_uri`) and accepts a token
  signed with an asymmetric algorithm, for that issuer and audience, unexpired within 30 seconds of clock skew, with
  an `email` the provider marks `email_verified`. A refusal answers 401 with a `Bearer` challenge. The provider needs
  no client secret on the server: it checks public keys only.
- **Google's Identity-Aware Proxy** (`FACTORY_MCP_IAP_AUDIENCE`, the MCP backend's audience on the load balancer): the
  assertion the proxy signs on every request it admits (`x-goog-iap-jwt-assertion`, checked in
  `src/teatree/mcp/iap.py` against Google's keys and issuer).

Both modes run one check (`src/teatree/mcp/signed_token.py`): the provider's keys are kept for five minutes, a token
with an unknown key id fetches them again at most once every 30 seconds, and a provider that does not answer lets
nobody in. A request without a valid token is refused with 401, before `initialize`; a plain identity header names
nobody. There is no shared token and no `--colleague` flag on this transport.

**Signing in can be the registration.** In either mode the signed email is looked up as the person's sign-in email
(the identity kept under the `google` platform key). An email nobody registered is refused with 403 before
`initialize` and registers nothing, unless the instance names a sign-up domain (the setting
`self_signup_email_domain`, empty by default, which leaves sign-up off; only the CLI sets it, never an MCP agent).
Then an account at that domain is registered on its first request: a user with no password and no admin right, and
the sign-in identity. No invite and no registry step. Registration needs the signed `email` at that domain and a
signed domain claim naming it: the proxy's hosted-domain claim `hd` (with an `email_verified` claim, when present,
set to true), or, behind an OpenID Connect provider, the claim `FACTORY_MCP_OIDC_DOMAIN_CLAIM` names; with no claim
named there, only registered people sign in. A missing or different domain claim registers nobody. An address that
merely ends in the domain (`@example.com.example.org`, `@sub.example.com`) does not match. A person an admin deactivated stays
refused and is not registered again, and so does an address an admin removed or replaced: it keeps a row on a
deactivated user, and an invite with that address gives it back. The one function that answers who a signed-in email is,
`OperatorIdentity.objects.signed_in`, lives in `src/teatree/core/models/operator_identity.py`; the MCP server is its only
caller, because the dashboard's own sign-in is another door: GitLab OAuth for a person with a registry row
([Invitation](blueprint/operators.md#invitation-a-first-sign-in-never-grants-rights)), which reads no sign-in email and which
self sign-up does not open.

A signed-in person has the role the operator registry gives them: an admin is served as an admin, everybody else
registered as a colleague, and a person who signed themselves up is a colleague. A person whose registry row is
inactive or removed stays refused. The first admin is the one `bootstrap_admin` registered
([Provisioning an operator](blueprint/operators.md#provisioning-an-operator)). The setting `mcp_every_caller_is_admin`,
off by default, serves everybody the registry doesn't refuse as an admin; only the CLI sets it. An admin puts a person
on the operator registry and runs
`operators invite <gitlab-handle> --google-email <you>@example.com`, which takes over the person that signing in
registered, so there is no second user, and links their GitLab handle and Slack id. Until then a person who signed
themselves up is known by their sign-in key, `google:<address>`, which names them on every audit row.

Every call runs as that person through the access table and leaves one row in `McpCallAudit` (who, which tool, ran /
refused / failed, duration, arguments after redaction); a write that reaches the send proxy names the person on its
`SendAudit` row, and an answer records them in the answer's `person` column.

**What each role is offered.** The tools a request is offered follow the role of the person it was signed for, on every
request:

- **An admin** gets every tool the stdio server offers an admin, each through the same gate as its `t3` command and
  attributed to that person: approvals, clears and bypasses, gate evidence, task state, ticket start, settings,
  issue labels and close, escalations, messages to the admins, merges, and every Slack, Notion, Sentry and SharePoint
  tool. Only the mailbox is absent.
- **A colleague** gets the reads, the writes on their own tickets and the own-account writes below.
  `tests/teatree_mcp/test_mcp_network_surface.py` and `tests/teatree_mcp/test_http_transport.py` build the lists from the
  real server and the real access table, and pin the colleague and admin tool lists.

| What | Tools | Who |
|---|---|---|
| Reads | `command_search`, `gate_status`, `loop_stats`, `factory_figures`, `config_setting_get`, `ticket_list`, `ticket_search`, `ticket_get`, `pr_for_ticket`, `task_list`, `worktree_status`, and the forge reads (`*_current_user`, `*_my_prs`, `*_review_requested`, `*_pr_author`, `*_pr_comments`, `*_issue`, `*_issue_comments`, `*_pr_list`, `*_pr_diff`, `*_pr_commits`, `*_repo_get`, `*_issue_search`, `*_issue_list_assigned`, `*_my_merged_prs`, `*_pr_get`) | every signed-in person |
| Record a note on an issue | `gitlab_issue_note` | an admin; a colleague on an issue of their own ticket |
| Open a ticket's merge request | `pr_create` | an admin; a colleague for their own ticket |
| Answer a question or an owner card | `question_answer` | an admin; a colleague on a question or card of their own ticket, or one routed to them |
| Change a message or reaction the factory bot put on Slack | `slack_edit`, `slack_delete`, `slack_unreact` | an admin; a colleague on a message of their own request |
| Store their own secret | `secret_write` | every signed-in person, for their own secret only |
| Approve a reviewed merge request | `review_approve` | a signed-in operator using their own forge account |
| Everything else the stdio server offers an admin (merge, clear, settings, ticket start, task create and complete, messages to the admins, issue create and labels, every Slack, Notion, Sentry and SharePoint tool) | | an admin |

The tools that read with a person's own connection (`slack_read_link`, `notion_query_mine`, `outlook_messages`,
`outlook_message`, `outlook_events`) are reads, so a colleague has them too. `secret_write` saves through
`UserSecret.objects.plug`, as the dashboard secrets page does; its audit row names the value without keeping it, and a
factory secret's name is refused as `t3 teatree factory_secrets set` refuses it. A colleague's `task_fail`, issue close and
`worktree_teardown` are not served on this transport, though a colleague's own stdio run keeps them; a person who needs
one asks an admin. `pr_create` and `pr_merge` move their ticket as their commands do. `question_answer` answers an owner
card as the owner's own session does: the card closes in Slack, the parked task resumes and the answer records the
signed-in person. Only a person signed in over HTTPS answers one, never a factory run, and an action card still needs
its own tap. Who may answer a question is the one rule in [who may
answer](intake-asks-before-it-starts.md#who-may-answer-a-card). `slack_edit`, `slack_delete` and `slack_unreact` change
only a message or reaction the factory bot put on Slack, read back from Slack, and only for the person whose request it
was; a thread parent people replied to is kept. `t3 mcp serve --http --read-only` serves the read tools alone.

For GitLab, connect your approval grant on the factory at `/login/oauth/gitlab/approvals/`. A collaborator's
signed-in `review_approve` call records consent for that request. An admin uses their recorded consent. On a
tracked review, the signed-in person must match its requester. GitLab receives an approval for the live commit
with a clean recorded review and green required checks. If the grant is renewing, retry after the new token
reaches the server.

### Peer work over HTTPS

The HTTPS server points clients to the persistent ticket, task and question tools. Factory-host sessions can use
the live mailbox with the worker's attended-session lease.

| Absent tool | Instead, over HTTPS |
|---|---|
| `agent_mailbox_self`, `agent_mailbox_peers` | `task_list` and `ticket_get` name the tasks that run and the ticket each belongs to |
| `agent_mailbox_send` | `question_answer` for a card waiting on you; for an admin, `task_create` to hand work to the factory |
| `agent_mailbox_inbox`, `agent_mailbox_wait` | `question_inbox` gives the IDs of open questions you can answer |

A post may not carry the signed-in person's own name: it goes out under the accounts the factory is configured with, and
the audit rows name the person. The network path, TLS, proxy and network policy in front of the role belong to the
operator of the deployment ([the MCP server over HTTP](deploy.md#the-mcp-server-over-http)).

To use it from Claude Code or Codex on your laptop you need an account the instance's sign-in admits and a client
address the endpoint admits; no `kubectl`, no exec right on the cluster, no `t3` and no wrapper file:

1. **Connect from an allowed address.** The operator of the deployment decides which client addresses reach the
   endpoint, in whatever fronts it.
2. **Behind the Identity-Aware Proxy, get through the proxy.** The proxy admits a Google account the operator has
   given access to. If the proxy answers 403, ask the operator for that access.
3. **Get a token the server accepts.** Behind an OpenID Connect provider, set `FACTORY_MCP_SIGN_IN_COMMAND` in the
   environment Claude Code starts from to a command that prints a fresh token of your provider for the MCP server's
   audience. Behind the proxy, sign in once with `gcloud auth login`: the plugin's header helper asks gcloud for a fresh
   Google ID token on every connection (a token lasts one hour), which works when the proxy accepts gcloud's own OAuth
   client as a programmatic client.
4. **Install the plugin** (above) and keep the preselected server.
5. In Claude Code, `/mcp` lists the plugin's `teatree` as connected; a call such as `ticket_list` answers as you, and
   your first call registers you.

### Optional: a remote `t3` command

Nothing needs it: every factory action a person takes goes through the MCP tools. An admin who wants to type a factory
command by hand can define a shell function that runs `t3` inside the factory's worker on the cluster. It keeps the
cluster credentials in a temporary folder it removes and never touches `~/.kube/config`. In the example below,
`<write-credentials>` stands for the command that writes the cluster's credentials to the file `KUBECONFIG` names
(on Google Kubernetes Engine, `gcloud container clusters get-credentials <cluster> --region <region> --project
<project>`):

```bash
t3() {
  local dir rc
  dir=$(mktemp -d) || return
  KUBECONFIG="$dir/config" <write-credentials> >/dev/null &&
    KUBECONFIG="$dir/config" kubectl -n factory exec -i worker-0 -c worker -- \
      env UV_NO_SYNC=1 UV_PROJECT_ENVIRONMENT=/opt/factory/venv \
      bash -c 'cd /src && exec uv run --quiet t3 "$@"' t3 "$@"
  rc=$?
  rm -rf "$dir"
  return "$rc"
}
```

A command run this way runs as the factory, with the factory's credentials, so it is an admin's tool. What it needs:

| Need | Granted by |
|---|---|
| A sign-in that can fetch the cluster's credentials, plus `kubectl` and whatever credential plugin the cluster asks for | yourself |
| The right to fetch the cluster's credentials | the operator of the deployment |
| A client address the cluster's API admits; it refuses every other source | the operator of the deployment, who adds your address to whatever fronts the API |
| Read access to the namespace `factory` (the built-in `view` role, no Secrets) | a RoleBinding naming you |
| `pods/exec` (`create` and `get`) on `worker-0` only | a Role and a RoleBinding naming you |

None of these rights is granted by an operator invitation. The command runs in the worker with the factory's own
credentials; how its audit rows name the person who typed it has not been checked. Through the MCP server, a call is
made as you.

### Optional tips

None of these is needed to use the factory.

- If the harness keeps asking before `glab` or `gh` commands you run often, an allow rule for them in your own Claude
  Code settings stops the prompts.

What else works for a colleague:

- **Slack.** Once an admin has registered and invited you (your GitLab handle and Slack id on the operator
  registry, see [Provisioning an operator](blueprint/operators.md#provisioning-an-operator)), you can write to the
  factory's bot in a direct message, or mention it in a channel the bot is a member of. It answers what it can read: the
  status of your merge requests and tickets, how something works. It writes nothing, merges nothing and runs no
  live control for you; a request for work goes to the admins as a card, and nothing starts until an admin says
  so (`src/teatree/agents/colleague_run.py`).
- **GitLab.** Issues and merge request comments. How an issue becomes work is in
  [What starts a ticket](intake-asks-before-it-starts.md), and how a merge request is reviewed and
  merged is in [the review loop](review-loop.md).
- **The skills**, through the plugin install above, without the factory.

### Dashboard roles

The dashboard has two roles, held as the Django groups `collaborator` and `admin`. The operator registry supplies
the membership: a person's registry role (`collaborator` or `admin`) puts their user in the one group of that
name, and a role change, a deactivation or a deleted row moves or takes it, so there is no second role table. An
admin is also staff; a staff user, or a member of the `admin` group, holds the admin role. Every dashboard address is guarded on the server, whatever the page
shows (`src/teatree/dash/access_policy.py` is the one table, and an address missing from it is for admins alone):

| Role | Reads | Changes |
|---|---|---|
| collaborator | the board, live work, cycle time, a ticket, health, loops, schedule, requests and sessions | the tickets they asked for: a legal transition and a phase to run |
| admin | every page | everything: settings, loops, schedule, skills, import and export, intake starts, commands |

A person with no role is sent to sign in, and `/dash/me/secrets/` stays open to every signed-in person for their own
tokens ([Provisioning an operator](blueprint/operators.md#provisioning-an-operator)). No per-person cap limits
a collaborator. Who can open the page is decided by who can reach the box.

## The factory hook set

The plugin registers no hook ([a laptop runs only the plugin](blueprint/agent-guide-runtime.md#a-laptop-runs-only-the-plugin-non-negotiable)). The hook set, `hooks/factory-hooks.json`, reaches a
session only through a factory home: the init role's `factory-hooks` step, and `t3 setup` where it runs, write it into
that home's `settings.json`, replacing the copy an earlier boot wrote from the same tree and keeping every other hook,
each command naming the tree
(`write_factory_hooks` in `src/teatree/cli/setup/plugin_registrar.py` is the one writer, `factory_hook_settings` in
`src/teatree/llm/claude_settings_template.py` the one renderer). A run pod copies that settings file, so every factory
session gets each hook once, and the eval runner's `production_hooks` lane passes the same fragment to its child. Each
command runs with the Python it finds (3.11 or later).

In the factory's Agent-SDK lane every hook is always on (`hooks/scripts/session_opt_in.py`, `factory_lane`). An attended
session that reads the same home gets nothing from any hook until it opts in by loading `/t3:interactive`: typing it
(the `UserPromptSubmit` row), the `Skill` tool call (the `PostToolUse` `Skill` row) or `InstructionsLoaded` naming it.
Nothing else opts a session in. `tests/teatree_llm/test_plugin_hooks_inert_until_opt_in.py` runs every registered command
for a session that never opted in and requires no output and no state.

"Runs on" below says where a hook does its work once the session is on: `admin session` for an
opted-in attended session that reads the factory home, `factory` for the factory's workers.

### On a laptop

No hook runs on a laptop (`tests/teatree_cli/test_laptop_needs_nothing_local.py` fails on a plugin that registers one).
A laptop session acts on the factory through the MCP tools, and each write tool runs the same gate as its `t3` command
on the server: a merge is the keystone `ticket merge` of an issued clear (`pr_merge`), a merge request is opened through
the ship gates and the title and description checks (`pr_create`), and a forge note or issue goes through the public-repo
leak check, the owner's-words check and the send proxy (`route_forge_write` in `src/teatree/core/send_proxy.py`). A
command a person types in a laptop shell, a raw `gh` or `glab` call among them, runs under that person's own login: only
the forge's own rules (protected branches, required approvals and checks) apply to it.

## The status line

A session that opted in shows the factory's figures on its status line:

```text
factory: seats 4/6 · queue 7 · mem 12/24G · disk 200/500G · load 2.5/8 · age 30s
```

Seats busy of the seats the factory has measured room for, tasks waiting, memory and disk used of the total (in
GiB: the limit that binds the worker's container, else the host's memory; the volume with less space left, the
workspace or the data volume), the worker's load over its cores, and how old the worker's reading is. This is the
one thing on a laptop that is a local process by nature: a plain shell script from the plugin that needs `bash` and
`curl`, and the token command for the sign-in. It needs no `t3`, `python` or `jq`, and runs on bash 3.2 with BSD tools
(`tests/test_statusline_portability.py`).

- **Where the numbers come from.** The worker builds the figures once from its own admission reading, at most every
  15 seconds, and stores them as one row (`src/teatree/core/factory_figures.py`, model `FactoryFigures`). The MCP tool
  `factory_figures` (a read open to every signed-in person) and `t3 worker status --json` (the `figures` key) read
  that row, so a server with no run pods and an empty home answers the worker's numbers, never its own. A figure
  whose input cannot be read is `null` with its reason under `unread`, never `0`; a reading older than 120 seconds
  nulls every figure and keeps `measured_at`; with no published row every figure is `null`.
- **What `?` means.** A `?` in place of one figure means that figure could not be read. `factory ? <word>` replaces
  the whole line: `pending` (the first refresh has not finished), `unreachable` (no answer, or a 5xx), `signed-out`
  (a 401, or no token from the sign-in), `refused` (a 403, or the server refused the caller), `no-tool` (the
  server's access table has no `factory_figures`), `error` (the tool crashed, or the reply was a protocol error),
  `no-curl`, `no-helper` (the refresh interpreter or token command is unavailable), `no-url`, `bad-reply`,
  `unsafe-cache` (the cache directory is not private to the current user), or `stale` (the cache is older than ten minutes). The age is the worker's own measurement time.
- **How it reaches the laptop.** `hooks/scripts/statusline.sh` checks the owner and permissions of the per-user cache
  (`${TMPDIR:-/tmp}/t3-factory-figures-<uid>`) before reading it. When the cache is two minutes old a detached refresh
  (`hooks/scripts/statusline_factory.sh refresh`) uses the shared Python client in
  `scripts/hooks/factory_mcp_client.py` to call `factory_figures` at the plugin's `mcp_url` and rewrites the cache.
  The URL comes from the person's `t3@…` entry in `settings.json` or the default in `.claude-plugin/plugin.json`. One refresh runs at
  a time. A dead owner's `refresh.lock` can be recovered after one minute. The curl budget is ten seconds
  (`FACTORY_FACTORY_REFRESH_BUDGET`), and the token goes to curl on stdin, never on its command line. The sign-in is
  `hooks/scripts/mcp_sign_in_header.sh`, the one place the token command is chosen. A session that
  never opted in sends no request and writes no file. Each call is one `McpCallAudit` row, so at most 30 an hour for a
  person while a session is on.
- **Turning it on.** Loading `/t3:interactive` runs `hooks/scripts/statusline_setup.sh`, which opts the session in
  and, when `settings.json` has no `statusLine`, adds one with `refreshInterval` 60. A `statusLine` the person already
  has is never changed: the script prints `kept your own status line` and the session says so. The absolute
  `…/hooks/scripts/statusline.sh` path the removed `t3 setup` installer wrote counts as the plugin's own: it shows the
  figures, `--check` fails when that file is missing or not executable, and it is never rewritten. A `settings.json` that
  is a symlink (a dotfiles setup) stays a symlink and the file it points at gets the `statusLine`. The command it writes
  reads `installed_plugins.json` on every render to find the installed `t3` plugin root, so a plugin update and a
  marketplace rename need no new setup. `t3 setup` runs the same script, and `t3 doctor` runs it with `--check`.

## The factory's Claude Code hooks

A factory home registers these (above); the plugin registers none. Commands run through `hooks/scripts/run-hook.sh`,
which picks the Python interpreter; the script column leaves that wrapper out.

| Hook file | Event | Matcher | Script | Purpose | Needs | Runs on |
| --- | --- | --- | --- | --- | --- | --- |
| hooks/factory-hooks.json | SessionStart | | `hooks/scripts/hook_router.py --event SessionStart` | Snapshot recovery after a compaction, hand-off pickup, loop-slot election, start advisories | the factory source, the loop registry | admin session, factory |
| hooks/factory-hooks.json | SessionStart | | `hooks/scripts/standing_rules_start.py` | Delivers the standing directives as session context | the published directives file | admin session |
| hooks/factory-hooks.json | SessionStart | | `hooks/scripts/stranded_work_start.py` | Delivers once the work the last session left stranded in this checkout | the stranded-work report | admin session |
| hooks/factory-hooks.json | SessionStart | | `hooks/scripts/gate_escape_deferred.py` | Replays deferred gate-escape audits and counts refused ones | `t3`, the gate ledger folder | admin session, factory |
| hooks/factory-hooks.json | PreToolUse | `Bash\|Edit\|Write\|NotebookEdit\|Grep\|Glob\|TaskCreate\|TaskUpdate` | `hooks/scripts/hook_router.py --event PreToolUse` | The tool-call gates (leaks, the admin's own words, main clone, pushes, MR metadata, plan, skills, delegation, the attended main-thread budget) | the factory source; some gates read the control DB | admin session, factory |
| hooks/factory-hooks.json | PreToolUse | `AskUserQuestion` | `hooks/scripts/hook_router.py --event PreToolUse` | Question fit, standing-grant check, Slack mirror of a question | the factory source, the control DB | admin session, factory |
| hooks/factory-hooks.json | PreToolUse | `mcp__.*[Ss]lack.*` | `hooks/scripts/hook_router.py --event PreToolUse` | Slack MCP write and self-DM guards | the factory source | admin session, factory |
| hooks/factory-hooks.json | PreToolUse | `^mcp__(?:[^tp\n].*\|t(?:[^e\n].*\|e(?:[^a\n].*\|a(?:[^t\n].*\|t(?:[^r\n].*\|r(?:[^e\n].*\|e(?:[^e\n].*\|e(?:[^_\n].*\|_(?:[^_\n].*\|_(?:_.*\|.*__.*))?)?)?)?)?)?)?)?\|p(?:[^l\n].*\|l(?:[^u\n].*\|u(?:[^g\n].*\|g(?:[^i\n].*\|i(?:[^n\n].*\|n(?:[^_\n].*\|_(?:[^t\n].*\|t(?:[^3\n].*\|3(?:[^_\n].*\|_(?:[^t\n].*\|t(?:[^e\n].*\|e(?:[^a\n].*\|a(?:[^t\n].*\|t(?:[^r\n].*\|r(?:[^e\n].*\|e(?:[^e\n].*\|e(?:[^_\n].*\|_(?:[^_\n].*\|_(?:_.*\|.*__.*))?)?)?)?)?)?)?)?)?)?)?)?)?)?)?)?)?)?)?$\|^ListMcpResources(?:Tool)?$\|^ReadMcpResource(?:DirTool\|Tool)?$` | `hooks/scripts/hook_router.py --event PreToolUse` | Refuses tools of an MCP server other than the factory's | the factory source | admin session, factory |
| hooks/factory-hooks.json | PreToolUse | `Agent\|Task` | `hooks/scripts/hook_router.py --event PreToolUse` | Dispatch gates: brief quotes and anchors, admission, blank general-purpose agents | the factory source, the control DB | admin session, factory |
| hooks/factory-hooks.json | PreToolUse | `CronCreate\|ScheduleWakeup` | `hooks/scripts/hook_router.py --event PreToolUse` | Refuses a cron that shells a loop the worker already drives | the factory source | admin session, factory |
| hooks/factory-hooks.json | PostToolUse | `Bash\|Write\|Edit\|Read\|Grep\|Glob\|TaskCreate\|TaskUpdate\|AskUserQuestion` | `hooks/scripts/hook_router.py --event PostToolUse` | Active-repo tracking, over-cap growth advisory, read dedup, classifier denials, the in-client answer of an attended question settling its linked row | the factory source | admin session, factory |
| hooks/factory-hooks.json | PostToolUse | `Skill` | `hooks/scripts/hook_router.py --event PostToolUse` | Records loaded skills; loading `/t3:interactive` writes the opt-in marker | the hook state folder | admin session, factory |
| hooks/factory-hooks.json | PostToolUse | `CronCreate\|CronDelete\|ScheduleWakeup` | `hooks/scripts/hook_router.py --event PostToolUse` | Tracks the session's crons and wake-ups | the hook state folder | admin session, factory |
| hooks/factory-hooks.json | PostToolUse | `*` | `hooks/scripts/owner_turn_context.py` | After a new prompt: memory recall and the standing directives now due | the transcript, the published directives file | admin session |
| hooks/factory-hooks.json | PostToolUse | `Agent\|Task` | `hooks/scripts/hook_router.py --event PostToolUse` | Records dispatched sub-agents | the hook state folder | admin session, factory |
| hooks/factory-hooks.json | TaskCreated | | `hooks/scripts/hook_router.py --event TaskCreated` | Scans a new todo item's text for a verbatim quote; never blocks | the factory source | admin session, factory |
| hooks/factory-hooks.json | InstructionsLoaded | | `hooks/scripts/hook_router.py --event InstructionsLoaded` | Records loaded skills; `/t3:interactive` writes the opt-in marker | the hook state folder | admin session, factory |
| hooks/factory-hooks.json | PreCompact | | `hooks/scripts/hook_router.py --event PreCompact` | Writes the snapshot a compacted session reads back | the hook state folder | admin session, factory |
| hooks/factory-hooks.json | SessionEnd | | `hooks/scripts/hook_router.py --event SessionEnd` | Stranded-work report for the next session; releases the loop slot | `t3`, the loop registry | admin session, factory |
| hooks/factory-hooks.json | Stop | | `hooks/scripts/hook_router.py --event Stop` | Turn-end gates: answer first, completion and evidence claims, standing goals, decision prose | the factory source, the control DB | admin session, factory |
| hooks/factory-hooks.json | SubagentStop | | `hooks/scripts/hook_router.py --event SubagentStop` | Flags a sub-agent that ended with no commit; releases its admission | the hook state folder, the control DB | admin session, factory |
| hooks/factory-hooks.json | UserPromptSubmit | | `hooks/scripts/interactive_prompt_opt_in.py` | A prompt starting with `/t3:interactive` writes the opt-in marker; nothing else | the hook state folder | admin session |

## MCP servers

| Plugin | Server | URL | Purpose | Runs on |
| --- | --- | --- | --- | --- |
| .mcp.json | teatree | `${user_config.mcp_url}` | The `mcp__plugin_t3_teatree__*` tools (tickets, forge, tasks and the other tools the access table offers the signed-in person), served over HTTPS by the factory's `t3 mcp serve --http`; the URL is the plugin option `mcp_url` and the header helper signs each request with a Google ID token | the factory's `mcp` role; the laptop starts no process |
