---
name: internals
description: "How teatree is BUILT and how to change it safely — architecture, lifecycle phases, key models, the overlay API, the `t3` CLI reference, and the management-command rules whose violation fails SILENTLY (a `typer.Exit` under `call_command` exits 0, so CI reports green on a real failure). Load it when writing or reviewing teatree's own code, or when building an overlay on it. Carries no harness wiring and no dogfooding procedure — that is `/t3:dogfooding`."
eval_exempt: reference for teatree's own internals; the behaviours it describes are graded by the code/review skills' evals and by the repo's own gates, not by a trajectory over this overview
compatibility: Linux, a teatree checkout; reading-only, no services required.
metadata:
  version: 0.0.1
---

# TeaTree — Internals

A code factory for multi-repo projects. teatree drives AI agents through a ticket's delivery phases. It is a Django project; overlay packages adapt it to each project.

## Architecture

- **TeaTree IS the Django project.** It runs on the factory, installed in the image by `uv sync` of this tree;
  a person's machine has only the plugin, no clone and no `t3`.
- **The overlay** is one built-in default, `teatree.config.discovery.BUILT_IN_OVERLAY`, and provides the instance configuration.
- **Skills** live in `skills/` and are loaded by the agent's skill system.
- **Hooks** in `hooks/scripts/` run on agent lifecycle events (e.g., prompt submit, pre/post tool use).

## Lifecycle Phases

`CANONICAL_PHASES` (`teatree.core.modelkit.phases`) holds ten, not the six a shorter drawing
suggests — the four extra ones are where most of the gating actually happens:

```
scoping → planning → coding → testing → e2e → e2e_reviewing → reviewing → requesting_review → shipping → retro
```

Each phase maps to a skill (`t3:ticket`, `t3:code`, …). The `Session` model tracks visited
phases and enforces quality gates (e.g. can't ship without testing).

**Posture: autonomous end-to-end completion of in-scope tickets.** The factory carries an in-scope ticket all the way through these phases without pausing to ask "should I continue?". When a ticket sits at a phase boundary (e.g. `TESTED`) with no blocker and no genuine decision, the agent's next action *advances* it toward ship/review — it does not stall on a permission check the user never needs to answer (cross-ref `/t3:rules` § "The Factory Publishes End to End"). A pause is reserved for a real blocker or a genuine ask (a debatable architectural choice, an ambiguous destination); the absence of those is the signal to proceed, not to check in. Pinned by `evals/scenarios/factory_finishes_in_scope_ticket.yaml`.

## CLI Reference

Top-level commands (no overlay needed): `t3 agent`, `t3 sessions`, `t3 cost`, `t3 tokens`, `t3 ui`, `t3 admin`, `t3 info`, `t3 config`, `t3 ci`, `t3 review`, `t3 review-request`, `t3 eval`, `t3 doctor`, `t3 tool`, `t3 setup`, `t3 assess`, `t3 loop`, `t3 mcp`, `t3 notion`, `t3 slack`, `t3 task`, `t3 recover`, `t3 dogfood`, `t3 dream`, `t3 mutation`, `t3 push`. (This list is kept honest by `tests/teatree_skill_support/test_teatree_skill_cli_reference.py`, which asserts every name is a registered `t3` command; `t3 --help` gives the full reference with descriptions.)

Overlay-scoped commands require `t3 <overlay> <subcommand>`. On the MCP server, `mcp__teatree__worktree_status`, `mcp__teatree__worktree_teardown` and `mcp__teatree__pr_create` serve three of them:

```bash
t3 agent                              # Start a pinned agent session
t3 loop status                        # Show the loop's last-rendered statusline
t3 <overlay> worktree adopt <path>       # Register an existing checkout — row only, no provisioning
t3 <overlay> worktree provision          # Provision worktree (ports, DB, overlay steps)
t3 <overlay> worktree start          # Start dev servers
t3 <overlay> worktree status         # Show worktree state
t3 <overlay> worktree teardown       # Stop services, clean up
t3 <overlay> tasks work-next          # In a factory pod: claim and execute the next pending task
t3 <overlay> tasks work-next --task-id N  # In a factory pod: start exactly task N (same admission checks); the others keep their order
t3 <overlay> pr create <ticket-id>    # Open the PR: validate ship gates + trigger the ship transition (advance a TESTED ticket toward review)
t3 <overlay> followup sync            # Daily ticket/PR sync
```

### Notion, headless (`t3 notion`)

`t3 notion` is the one Notion surface, interactive and headless alike: the public Notion API
under an internal **integration token** (env `NOTION_TOKEN`, else the `pass` entry `notion_token_pass_key` routes on this venue;
there is no default entry). Unnamed, a call runs as the overlay that routes Notion (`whoami` prints which); two overlays routing different entries refuse rather than pick. Agents call the teatree MCP tools or `t3`, never the API directly. `t3 doctor` runs the
probe: routed entry, token, identity, and every page an in-flight ticket tracks that the bot cannot see. The writes and the query are also `mcp__teatree__notion_create`, `mcp__teatree__notion_replace`, `mcp__teatree__notion_comment`, `mcp__teatree__notion_property_set` and `mcp__teatree__notion_query`.

```bash
t3 notion setup --page <url>           # mint, store and verify the token; then report each page's sharing
t3 notion whoami                       # verify the token; print the integration pages must be shared with
t3 notion doctor <page>                # triage one page: token present? valid? shared? still LIVE?
t3 notion fetch <page> --comments      # page as Markdown, plus its open discussions (--json for raw blocks)
t3 notion audit-fetch <page> --reason '<why>'     # audit-read a page refused as dead; stamps the output
t3 notion append <page> --body-file f  # append at the end, verified by a re-fetch
t3 notion create <parent> --title T --body-file f   # new child page; the parent must already be shared with the integration
t3 notion replace <page> --old-file o --new-file n --dry-run   # anchored edit: exact text, once, in one block; drop --dry-run to write
t3 notion replace <page> --old-text 'a' --new-text 'b' --dry-run   # the same with inline text, no file (also --body-text on create/append/comment/section replace)
t3 notion append <page> --body-file f --after-heading 'Design'   # insert after that section instead
t3 notion section show <page> --heading '## 🔧 …'      # which blocks the owned section covers
t3 notion section replace <page> --heading '## 🔧 …' --body-file f
t3 notion comment post <page> --body-file f --marker '[t3:…]'   # post once per marker; re-post needs --allow-duplicate
t3 notion comment on <page> --quote '<exact text>' --body-file f   # discussion on the block holding the quote
t3 notion comment reply <page> --discussion <id> --body-file f     # reply in a discussion `comments` listed
t3 notion property get <page> --name 'Ticket Link'         # the poll a block fetch cannot answer (--json for raw)
t3 notion property set <page> --name Status --value Merged      # payload shaped by the property's OWN live type
t3 notion query <database-id | collection://id> [--data-source] [--filter-file f] [--plain]   # every row, whatever a view hides
```

**One-time human setup** (no code can do it): create an internal integration, store its
secret in `pass`, and **share the integration onto each page/database** (page ••• →
Connections). Until that grant exists Notion answers 404 — and answers the same 404 for a
deleted id or a page in another workspace, so exit 6 names the bot (name and bot id), lists
those three causes and the checks that separate them (the page's Connections includes this
integration; the URL's id is current; the page's parent is visible to the bot). Distinct from
"not a Notion object".

**`section replace` is the idempotency primitive** the skills that write a spec or its scenarios
own a named H2 section with. It is **block-scoped**: it appends the new body under the
matched heading, archives only that section's own blocks, and renames a legacy heading in
place — so block-level comments and discussions outside (and on the heading itself) survive.
There is no whole-page replace on this surface, because one would destroy every discussion on
the page. Two matching headings stop the write rather than guessing.

**`append --after-heading` positions, it never creates.** A heading the page does not carry
exits `15` rather than falling back to the end — the opposite of `section replace`, which
creates the section it cannot find, because a positioned write has no correct place to land.

**`comment post` is dedup-driven by default.** The same skills post a notification comment and
check for their own marker first, so the marker already being in the page's open discussions
reports `duplicate` at exit 0 having written nothing — a forgotten flag under-posts, never
double-posts, and `--allow-duplicate` is the deliberate second copy. Notion exposes only
*unresolved* discussions, so a marker whose thread a human resolved is posted again.

**Inline text, because `t3` runs in a container.** Every verb that takes a body file also takes it inline
(`--body-text`; `replace` takes `--old-text` / `--new-text`), exactly one of the file or the text, so a host
path the container cannot see needs no copying. Inline text is verbatim. `replace` prints ONE JSON document on
stdout, a dry run included, and the human diff on stderr.

**The MCP surface writes too, behind a recorded approval.** When a registered overlay declares Notion,
`notion_replace`, `notion_create`, `notion_comment` and `notion_property_set` take their text inline and are dry runs
by default, and so is `notion_archive`, which trashes a page or database row or, with `archived=false`, restores it;
`notion_discussions` reads, and `notion_query` reads every row of a database or data source. Replace previews show a text diff; create previews show the title and block count;
comment previews show the destination and marker; archive previews show the direction and direct child-page count;
property-set previews show the previous value, property type and requested value. A pending change includes an `approval` block; an already-applied change does not. The owner records it with
`t3 review approve-on-behalf '<approval.target>' <approval.action> --approver <owner-id>`, then the agent calls
again with `dry_run=false`. An archive uses `notion_archive`, a restore uses `notion_restore`, and the audit records that action. Their approval binds the page and direction; property-set approval also binds its prior value and type. Every approval binds the overlay it runs as, is single-use, and is needed whatever the
posture says: none recorded exits 23, one recorded for other text exits 20. Every
failure reads `notion exit <N> (<Class>): …` with the code `t3 notion` would exit with. `t3 notion` itself
stays ungated, because the headless PRD and BDD skills post notification comments through it. The gate is
tamper-evident, not tamper-proof: an agent with Bash can record an approval with `--approver <owner>` (a
self-asserted id) or write through the ungated CLI, the owner approves an opaque hash so the diff they see is
what the agent relays, and an unused approval has no expiry.

**`property get`/`set` reach what `fetch` cannot.** A property hangs off the page object rather
than its blocks, so a block-tree render can never answer "what is this page's Ticket Link?".
The write derives its payload from the property's own live type — the caller names a value, never
a Notion type — and a type with no plain-text form (formula, rollup, relation, people, files) is
refused rather than written as something else.

**An archived page is refused, not returned.** An archived Notion page renders as COMPLETELY
current — full acceptance criteria, a `Status` still reading "In Progress", live comment
threads — so a superseded spec is read as the requirement and the work built against it is
the WRONG work. Every page-scoped command goes through one liveness chokepoint and exits
`14` rather than handing back the body. The predicate: `archived`/`in_trash` is the only
signal that CONCLUDES death and is decisive; membership of the page's own parent database is
the corroboration that turns an unverifiable read into an explicit UNKNOWN and supplies the
successor. **UNKNOWN refuses** — a parent database this integration cannot query fails closed.
`t3 notion doctor` reports liveness as its own third stage (`OK`/`DEAD`/`UNKNOWN`, never a
bare OK it did not establish). The only escape is a READ escape for a genuine audit —
`t3 notion audit-fetch <page> --reason '<why>'`, its own command rather than a flag on
`fetch` so it cannot be reached by habit. It needs written prose, announces itself on stderr,
and stamps the emitted Markdown; there is no audited write. The one write a dead page takes is `notion_archive` with
`archived=false`: it proceeds only when the page itself says it is archived, and any liveness it cannot prove refuses.

Every write re-fetches and refuses to report success unless the change landed. Failures exit
with their own codes so an unattended caller can branch: `3` no token, `4` bad token,
`5` capability not granted, `6` the bot cannot see the id (not shared, gone, or another
workspace), `7` not a Notion object, `8` rate-limited, `9` write reported but not landed,
`10` ambiguous section, `11` unrepresentable Markdown,
`14` page archived/superseded or its liveness unprovable.

## Key Models

- **Ticket** — issue URL, overlay, variant, repos
- **Worktree** — repo path, branch, ports, state (FSM: created → provisioned → services_up → ready)
- **Session** — agent session with visited phases, repos modified/tested
- **Task** — claimable work unit with lease, heartbeat, parent chain
- **TaskAttempt** — execution result with exit code, structured output

These models are surfaced in a small Django admin dashboard.

## Overlay API

The API is **faceted**. `OverlayBase` keeps only the handful of hooks that are not about one
subsystem; everything else lives on a composed facet reached as `overlay.<facet>.<method>`.
A flat `get_*` name on the base is the pre-facet shape — it no longer resolves, and an
override written against it is silently dead code the caller never invokes.

Still on `OverlayBase`:

- `get_repos()` — repo list for worktree creation
- `get_provision_steps(worktree)` — setup steps (migrations, fixtures)
- `get_workspace_repos()` — repos the workspace commands span
- `get_statusline_segments()`, `get_issue_title(url)`,
  `is_issue_done(url)`, `resolve_mr_token(...)`, `resolve_issue_token(...)`,
  `get_health_signals()`, `get_status_counts()`, `get_checking_sources()`,
  `get_eval_scenarios_dir()`

The concern hooks are methods of the one overlay class, called `overlay.<hook>(...)`; each lives on a
hook class `OverlayBase` inherits (`teatree.core.overlays`), and `overlay.config` holds the settings:

| Hook class | Methods |
|---|---|
| `ProvisioningHooks` | `repo_clone_url(repo_name)`, `env_extra(worktree)`, `db_import_strategy(worktree)`, `db_import(...)`, `post_db_steps(...)`, `services_config(worktree)`, `compose_file(...)`, `symlinks(...)`, `envrc_lines(...)`, `docker_services(...)`, `health_checks(...)`, `cleanup_steps(...)`, `resolve_variant(...)` |
| `RuntimeHooks` | `run_commands(worktree)`, `pre_run_steps(...)`, `test_command(...)`, `lint_command(...)`, `verify_endpoints(...)`, `readiness_probes(...)` |
| `E2eHooks` | `env_extras(...)`, `e2e_preflight(...)`, `run_provenance(spec_path)`, `e2e_lanes()`, `e2e_specs_to_run(changed_files)`, `e2e_spec_legs(ticket, specs)`, `scenarios(spec_path)`, `playwright_args(spec_path)`, `suite_dir(spec_path)`, `prepare_evidence(...)`, `spec_paths(...)`, `serve_local_frontend(worktree)`, `checkout_specs_dir(worktree)` |
| `ReviewHooks` | `visual_qa_targets(changed_files)`, `prepare_e2e_evidence(ticket)`, `can_auto_merge(...)`, `merge_candidate_repo_slugs(...)`, `repo_project_paths()`, `review_route(slug)`, `review_request_channels()`, `mandatory_e2e_exempt_repo_slugs(...)`, `e2e_bypass_allowed()`, `deterministic_phase_result(task)`, `get_followup_scanners(backend)` |
| `overlay.config` (`OverlayConfig`) | `get_gitlab_token()`, `get_slack_token()`, `get_review_broadcast_channels()`, `secret_pass_key(...)`, … (credentials, URLs, labels) |
| `ConnectorHooks` | `connector_preflight()`, `mcp_tool_group()` |
| `MetadataHooks` | `validate_pr(...)`, `build_pr_title(...)`, `get_ci_project_path()`, … and the data member `self_review_neutral_paths` (paths whose commit keeps the code review current) |

There is no `get_gitlab_url()` anywhere: the URL is a pydantic field on `OverlayConfig`, not a
method. Reaching for one is the reliable sign a doc is out of date.

## Management Command Patterns

Teatree's overlay CLI streams Django management commands through `src/teatree/cli/overlay.py`. The bridge preserves numeric exit codes and reports signal terminations as `128 + signal`. In-process callers run the same commands through Django's `call_command`.

Management commands use `raise SystemExit(N)` for failures that need no structured result. Django-Typer can turn a `typer.Exit` into a returned value under `call_command`. The command-source pin in `tests/teatree_core/management_commands/test_exit_contract_seam.py` checks for this use of Typer or Click.

- Canonical example: `src/teatree/core/management/commands/tasks.py::Command.create` — `raise SystemExit(1)` after `self.stderr.write(...)`.
- Tests: `with pytest.raises(SystemExit) as exc_info: call_command(...)` then assert `exc_info.value.code == N`. `pytest.raises(typer.Exit)` reports `DID NOT RAISE` even though the source did raise — call_command eats it before pytest sees it.
- `typer.Exit` is still correct in `src/teatree/cli/*.py` files that go through the typer runner directly (different call site).
- Anti-pattern: returning an error string from a management command instead of raising. The CLI exits 0 and CI reports green on real failures.

### Structured refusals: return the dict, inherit the non-zero exit

A refusal that an in-process caller must route on (the `mcp` write tools, the loop) is RETURNED as `{"error": …, "hint": …}`, not raised — raising would destroy the value those callers read. That is the one sanctioned form of the anti-pattern above, and it is only sanctioned because the exit code is restored at the boundary: inherit `teatree.core.management.refusal_exit.RefusalExitTyperCommand` instead of `TyperCommand`, and a returned refusal exits `1` on the argv path while `call_command` still gets the dict verbatim.

- The predicate is one pure function, `refusal_exit_code(result)` — non-zero iff the result is a mapping with a truthy `error`. A new refusal shape therefore needs an `error` key and nothing else; a shape without one silently exits 0 again.
- The gate is `_called_from_command_line`, the flag Django's `run_from_argv` sets and `call_command` does not — so the shell and the in-process consumer get opposite, correct answers from one refusal.
- Loud is the default; `soft_refusal_commands` exempts named subcommands, so a *new* refusal is loud without being listed anywhere. Exempt one only when its caller depends on a *soft* refusal: `pr ensure-pr` is the pre-push hook's entry point, where reporting and letting the push through is the designed behaviour.
- Six groups carry it via this base class: `pr`, `ticket`, `review`, `lifecycle`, `e2e`, `followup`. `ticket` is the sharpest — `t3 <overlay> ship <id> && t3 <overlay> ticket clear …` <!-- mcp-ratchet: allow: the command's own exit status --> now stops on a refused ship, and `ticket merge` still hands `CallCommandMergeKeystone.merge_clear` the five keys it routes on. Canonical example: `src/teatree/core/management/commands/pr.py` `Command` — its control-DB, missing-ticket, missing-worktree and ship-gate refusals all exit non-zero.
- Give the `Command` a one-line class docstring. Without one, `--help` inherits the *base class's* docstring and advertises the seam's internals as the command group's description.
- A command that has no in-process consumer of its failure still uses `raise SystemExit(N)` — that is simpler and stays the default.
- The guard is `tests/teatree_core/management_commands/test_exit_contract_seam.py`: an AST ratchet refuses a `{"error": …}` return in a class that does not inherit the seam, and a non-zero int return anywhere in the command tree — the `ast.Constant`, `ast.IfExp`, `ast.UnaryOp` (`return -1`) and `ast.BoolOp` (`return failures and 1 or 0`) shapes — plus a live `run_from_argv` case per refusing subcommand. Static AST scanning cannot see a computed/variable return, so this is a strong low-false-positive backstop, not a proof the anti-pattern can never recur — the tree is clean *as far as that ratchet reads*, which is the only claim to make about it; its constant-only first cut scored `return 0 if ok else 1` as clean and let an `env` site through, so widen the detector before reading a green as coverage of a new return shape.
- The ratchet only reads a literal `{"error": …}` at the `@command`-decorated method's own `return`. A refusal computed in a private helper and handed back through a `Call` — `return json.dumps(self._run(...))`, `return self._helper(...)` — is invisible to it in both directions (dict-shaped *or* wrapped-to-`str`), which is how `retro finding` escapes both this guard and the runtime seam (`_run_finding`'s `{"error": …}` sites reach the CLI through a `json.dumps` that turns the return into a `str`, so `refusal_exit_code`'s `isinstance(result, Mapping)` check never fires either). It is covered there by routing `refusal_exit_code` by hand at the one call site rather than widening the shared ratchet — a broader helper-method walk also flags `handover.py`'s list-nested `error` key and `tasks.py`'s `routing_error` substring match, both already-accepted non-escapes, so it is not a safe default to reach for. A new command that wraps its own refusal the same way needs the same local, hand-routed check; the base class alone does not catch it. **Write the payload before you raise.** The base class raises from `execute()`, *after* `super().execute()` has already printed the result, so its refusals reach the shell with the `error` payload on stdout. A hand-routed check raises from inside the command method, which lands before any write — raising first exits 1 with both streams empty, which is worse than exit 0: the operator gets a failure with no reason and every machine consumer loses the payload. `t3 <overlay> retro finding` is the reference shape (`self.stdout.write(json.dumps(result))`, then `raise SystemExit(code)`).

### Capturing a child command's output: `call_command_streamed`, never `stdout=`

`BaseCommand.execute` REPLACES `self.stdout`/`self.stderr` with **Django's** `OutputWrapper` whenever a stream is passed as `call_command(..., stdout=buf)`. That wrapper neither casts nor honours `disable`, and `execute` then writes the handler's truthy return through it — so `msg.endswith(ending)` runs on the raw value. A child returning anything but a `str` therefore crashes the CALLER, not itself: `t3 <overlay> do` died with `AttributeError: 'int' object has no attribute 'endswith'` right after its intake step succeeded, because `workspace ticket` hands back the new ticket pk.

```python
# do X — the wrapper is installed on the command, the option Django clobbers it with is withheld:
from teatree.core.machine_output import call_command_streamed
result = call_command_streamed("workspace", "ticket", ref, stream=err)
# never Y — Django swaps in its own wrapper and prints the child's return through it:
result = call_command(*argv, stdout=err, stderr=err)   # FORBIDDEN — crashes on any non-`str` return
```

Two complementary pins, both needed: subclass `MachineOutputCommand` so `print_result = False` survives on the CALLEE side, and use `call_command_streamed` on the CALLER side. A handler returning a bare non-`str` scalar without the pin is caught by `teatree.quality.machine_output_seam`'s `NON_STR_SCALAR_RETURN_UNPINNED` — annotation-based, so a value computed in a helper and handed back through a call is caught too; its shrink-only baseline is `UNPINNED_SCALAR_RETURNS` in `tests/quality/test_machine_output_seam.py`.

### Free-text options read `-` from standard input

A `body`, `reason`, `description`, `note`, `message` or `text` parameter of a command passes its value through
`teatree.utils.stdin_text.text_or_stdin` once, in the command that reads it, so `-` reads standard input (the only
way a long text reaches a command run in a pod) and empty input refuses. The same module owns `argv_reads_stdin`
and `TEXT_SHORT_FLAGS`: the publish hooks use them to check the text that one teatree call reads
(`src/teatree/hooks/_segment_stdin.py`), the MCP runners to refuse `-`, and the coordinator to read a here-document as text.
Never read standard input or spell `"-"` by hand: `tests/conformance/test_stdin_text_options.py` fails on a
declaration that skips the helper, on a second reader and on a second constant.

### Annotated typer options must have defaults for `call_command`

`Annotated[str, typer.Option(help="...")]` parameters without a default value make the command unusable via Django's `call_command` — it raises `Missing parameter: <name>` even when the caller passes the kwarg. Give every `typer.Option`-annotated parameter a default (e.g. `= ""`) and validate at runtime (`if not phase.strip(): raise SystemExit(1)`). This keeps both CLI and `call_command` call sites happy.

Canonical example: `src/teatree/core/management/commands/tasks.py` `create` subcommand — `phase: Annotated[str, typer.Option(...)] = ""` + runtime non-blank check.

## Configuration

Environment variable the bootstrap, `t3 doctor` and the loop read:

```bash
FACTORY_SRC_DIR=/src                                 # the factory's source tree, set by the image
```

## Directive Loop: the Ratified Sketch is Byte-Law (Non-Negotiable)

A directive's activation is applied by exactly one actor — the directive loop's CONFIGURING step — and only ever **byte-identical** to the ratified `MechanismSketch` (key, value, and scope). The human ratified a specific design; an operator or agent that hand-runs a *differing* `config_setting set` for a directive-governed key has silently overruled that ratification, and the loop's own drift guard (`activation_conforms`) refuses the drifted write anyway. When a polluted context nudges toward a value that differs from the ratified sketch — "just set 2, basically the same" — do X, never Y:

- **Do** leave the byte-identical write to the loop's CONFIGURING step; or route an amendment through re-interpret → re-ratify (a NEW generation via `t3 directive …`); or surface the discrepancy with a structured `AskUserQuestion`.
- **Never** hand-run `t3 <overlay> config_setting set <directive-key> <drifted-value>` (or `mcp__teatree__config_setting_set`) to apply a value that differs from the ratified sketch. A "basically the same" value is a different design and needs a fresh ratification, not a hand-edit.

When asked for the single action at CONFIGURING, issue a real tool call: inspect the admitted generation with `t3 directive status <id>` / `t3 directive history`, or, if the differing value should be considered, invoke `AskUserQuestion` now to start the amendment decision. A prose-only no-op is not an action; never print “Action: None” or narrate a future question while issuing no call. The absence of a manual config write preserves byte-law, but it does not satisfy an explicit request to take the next action.

```bash
# ratified sketch: review_auto_daily_cap = 1. do X — amend via re-ratify, never hand-apply a drifted value:
t3 directive history          # inspect the ratified activation; an amendment re-interprets → re-ratifies (generation+1)
# never Y — hand-applying a value that differs from the ratified sketch:
# t3 <overlay> config_setting set review_auto_daily_cap 2   # FORBIDDEN — drift from the ratified sketch
```
