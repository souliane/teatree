# How skills reach an agent

Skills supply the methodology an agent uses for a task. They complement the
factory's deterministic state transitions and checks: a skill can explain how
to investigate or write a change, while code decides whether an attempted
transition has its required evidence.

## Selection and dependency expansion

```mermaid
flowchart LR
    Request[Phase and project context] --> Select[Select root skills]
    Select --> Expand[Expand required dependencies]
    Expand --> Order[Load dependencies before dependents]
    Order --> Runtime[Build agent context]
    Runtime --> Work[Use the selected workflow]
```

`src/teatree/skill_support/loading.py::SkillLoadingPolicy` selects skills from
explicit phase, ticket and project context. Agent declarations are read by
`src/teatree/skill_support/agent_declarations.py::agent_declared_skills`.
The launch context uses those declarations for the agent that is actually run.

A skill's `requires` entries are hard dependencies. The resolver follows them
transitively and orders dependencies before their dependents. `companions`
are suggestions, not another transitive dependency chain. The implementation
is `src/teatree/skill_support/deps.py::resolve_requires` and
`src/teatree/skill_support/deps.py::companion_suggestions`.

## Keep the useful context small

A headless run has 96 KiB for its system context. When the instance configures skills for the step, the dispatcher first shortens the intake survey, optional companion descriptions and the previous task result, then other embedded skill bodies. The configured skills and their direct requirements keep their full text whenever those cuts make enough room. If the required bodies still exceed the limit, the run receives a required load instruction naming each missing full file. The handoff file pointer has its own reserved space.


The entry file carries the decisions that change an agent's behavior. Detailed
procedures belong in linked references read when that procedure is needed.
This progressive disclosure matters because every always-loaded paragraph
competes with the task and the source evidence in the model's context.

Discovery text comes from each skill's frontmatter. Tool-consumed skill and agent files stay in their registered
locations. Explanations of the mechanisms live in this topic tree, so discovery
and architecture do not become competing manuals.

## Documentation as a maintained workflow

`writing-docs` starts from a named page, its source-map entry and a checked source
diff. A refresh is limited to that page and its review stamp. Generated regions
come from their renderers, while narrative claims are re-derived from source and
reported as changed or still supported.

Deterministic checks validate scope, local links and named references. The weekly
refresh selects stale pages without a model call; a selected task uses the
configured phase/model policy. These checks do not grade the meaning of prose,
so an independent review still judges the explanation against the code.

## Weekly refresh and its custody

The `docs_refresh` loop checks mapped source changes on its weekly timer. An
absent map or a fully reviewed, unchanged corpus produces no task and no agent
run. Unreadable history, a shallow clone or an unreadable forge observation
holds the scan. An image deploy runs from a baked tree with no history of its own, so the
scan reads the one clone under the clone root that holds the tree's generation commit. Pending work and an open refresh pull request suppress another
batch, including across weekly timer firings.

A selected batch contains at most five ranked pages. Its versioned repository,
main revision, page entries and review bases are frozen in the owning ticket's
`docs_refresh_batch` data before task admission. A row lock and one transaction
bind persistence to task creation; a failed write admits no partial batch. The
prompt and scope checkers reload that durable input instead of trusting a scan
signal. The representation lives in `src/teatree/docs_refresh_batch.py`.

The phase uses the configured cheap tier, runs `writing-docs` for the selected
pages and has no subtask-dispatch capability. It creates its registered checkout
through the workspace CLI and earns a normal reviewed plan before editing.
Staged and cumulative changes may touch only the selected narrative pages and
their review stamps. Generated regions, mapping coverage, check configuration,
rules, renames and deletions are outside a refresh's write scope.

The normal publishing seam opens a draft with the shared refresh branch prefix.
Closing it without merging advances no main-branch stamp. Existing installations
receive the new loop row off; fresh present/afk presets enable its weekly timer.
See [loop scheduling](loop-topology.md) and [shipped settings](configuration.md#generated-settings-reference).

Review stamps distinguish an unreviewed import, a newly introduced and reviewed
page, and a later review against a verified main ancestor. Introduction resolves
through main's first-parent history after merge. A source change that arrives
while a refresh is reviewed remains visible after that refresh merges.

## Reference detail

### <a id="detail-bef4b0878460"></a>§11.6 Progressive disclosure in skills

**§11.6 Progressive disclosure in skills.** A long SKILL.md carries its **decision-relevant spine** — the trigger, the do-X-never-Y verdict, and any always-gated safety list — and moves the mechanics behind each rule (step-by-step procedure, config precedence chain, per-flag rationale, worked recipes) into `skills/<skill>/references/*.md`, split largest-section-first. A spine entry names its reference by repo-relative path, and every dispatch can follow it. The embedded skill block opens with one reach line (`skill_injection` → `skill_files.reach_line`) naming the absolute directory `skills/<skill>/…` paths live in; it leads every embed, so a budget cut sheds lifecycle tail sections before it could reach the line. Lane A keeps `Read` on every phase allowed `read_file` (the headless dispatch denies only the external-contact built-ins, `src/teatree/agents/_runner_options.py` `_EXTERNAL_CONTACT_BUILTINS`). On Lane B, `Read` falls back to an exact registered skill file when the worktree jail refuses or misses the path — `agents.skill_files.SkillFileIndex` registers `<root>/<skill>/SKILL.md`, `<root>/<skill>/references/*.md`, and `<root>/rules/RULES.md` as regular, non-symlinked files over `harness_skills_dirs()`, and answers only exact key or registered-path matches, so `..`, look-alikes and any other file under a skills root resolve to nothing. The worktree copy wins over the registry, so a ticket editing a skill reads its own copy. A phase allowed `read_file` with no worktree gets a `Read`-only toolset over those files (`lane_b.filesystem.build_skill_file_toolset`); Grep/Write/Edit stay jailed, and the `_NONE` phase (`short_describe`) stays toolless. Content **moves**; removing a rule is a separate reviewed decision. Progressive disclosure composes with — and does not replace — the two bundle-level levers: **phase-scoped loading** (only the skills a phase needs are embedded) and **summary demotion** (a non-primary skill in a dispatched bundle gets a one-line companion entry naming its absolute `SKILL.md` to `Read` when it applies, or saying no body resolves on this host, rather than its full body). This is the design rule the `/t3:rules` § "Split Long Skills With Progressive Disclosure" prose enforces on authors. `skills/rules/SKILL.md` is the canonical instance: because `rules` is embedded in full on every lifecycle dispatch, it is an always-embedded core (≤ 19,456 B) holding every Non-Negotiable rule's trigger and verdict as a stub naming its `skills/rules/references/<file>.md`, and every original section lives verbatim in exactly one reference file (`tests/conformance/test_rules_skill_split.py` pins the ceiling, section survival, and that every `§ "<title>"` citation of the rules skill resolves). Its sibling `skills/rules/RULES.md` holds the nine always-on rules, ranked by importance; the core's preamble, `AGENTS.md` and `CLAUDE.md` link it before their first section (`tests/conformance/test_always_on_rules.py`). The read-only executor embeds that document before the rules core, resolving it beside the selected `skills/rules/SKILL.md`; a missing document refuses the dispatch before the harness opens. Rules eval scenarios grade the reference that holds their section, derived by the corpus generator from the headings on disk.

### <a id="detail-703f6d38ce54"></a>Skill dependencies, briefs and supply

Skills live in `skills/*/` — one `SKILL.md` + optional `references/` per skill. When installed as a plugin, skills are namespaced under `t3:` (e.g. `/t3:code`). The lifecycle skill set is `code`, `debug`, `test`, `review`, `review-request`, `ship`, `ticket`, `workspace`, `handover`, `next`, `retro`, `setup`, `platforms`, `rules`. The read-only auxiliary skill `checking` sits alongside it — the what-did-I-miss report, the pending deferred questions, the daily follow-up routine, and the session's task list (via `tasks list --session`) plus the in-session harness-TODO maintenance discipline — the agent reconciles its live `TaskList`/`TaskUpdate`/`TaskCreate` list against the conversation each turn, aided by the read-only `tasks reconcile-checklist` emitter; the factory cannot write the live harness list from a hook/subprocess, so this maintenance is an in-session discipline, not a background job).

Skills declare dependencies via a single YAML frontmatter `requires:` field (transitive, topo-sorted, cycle-checked). The closure resolves against one index over every skill root (`skill_support.index`: this checkout's `skills/`, then `~/.agents` and `~/.claude` skills, first root wins — the same precedence as the embed), so an apm-installed skill expands like an in-repo one; a member no root holds a `SKILL.md` for warns, read from the filesystem, and passes through. The seven owned methodology skills (`verification-before-completion`, `writing-plans`, `test-driven-development`, `systematic-debugging`, `receiving-code-review`, `requesting-code-review`, `finishing-a-development-branch`) ship in this tree and load through the same dependency resolver. `ticket` requires `writing-plans`; implementation, debugging, review and shipping retain their methodology edges. External framework companions remain pinned in `apm.yml`; owned skills have no external provisioning dependency.

Headless planning adapts an external interview skill into one investigation pass: facts come from the code, ticket and PRD; recommendations state assumptions and reasons; unresolved scope or architecture choices use durable question cards while the plan continues provisionally. External skill prose grants no additional tool or posting authority. An overlay may supply `metadata.planning_question_recipient` to route those cards; delivery and reply authorization share `question_addressee`, and an absent callback preserves requester routing. Owner-kept decisions retain their existing approval path. An overlay answer scanner applies a planning reply to ticket context and stamps `applied_at` in one transaction, without parking or restarting the plan.

The managed Claude settings template caps skill listing descriptions at one character, so each session sees skill names while a selected skill still loads its full body. The host drift check and container seed enforce the same cap.

Raw Agent-tool briefs use `t3 <overlay> skill-preamble` for only the skills named in the brief: aliases render once, framework stack skills render as required load directives, and other requested skills embed their bodies. An unresolved skill still fails the command.

**Coordinating and interactive skills.** `skills/coordinating` holds the coordinator's operating instructions: the factory watch with BLOCKING findings first (`references/factory-watch.md`), unblocking by review and merge through the keystone, draining stranded work (`references/stranded-work.md`), owner cards and agent asks inside the four owner limits, file-and-enqueue, and the mailbox both ways. It is headless-first — `requires: [rules]` only, naming no harness and no attended session — so it reads the same wherever the coordinator runs. `skills/interactive` is the attended-session delta: it `requires` `coordinating`, links it, and keeps the authoring-gate exemptions, the delegation and plan-first rules, the session-end work check, skill loading and engagement, the standing directives, the `live` commands and the Claude-only hooks. Loading stays explicit on both sides: a coordinator phase declares `coordinating` in its `agents/*.md` `skills:` list (`answerer` today); an attended session loads both. The dependency runs one way: `interactive` may require or load factory-side skills, and no other skill's `requires:`, no agent definition, no overlay `companion_skills`/`stage_skills` entry and no dispatch bundle names or loads it (`tests/conformance/test_interactive_is_the_top_layer.py`). `tests/conformance/test_coordinating_skill_split.py` pins the `requires` edges, that no sentence of eight words or more is written in both skills, that each section of the original skill has one home, and the size ceilings.

**Skill supply control.** The dashboard's Skills inventory separates teatree-required prompt skills from user-managed Claude installs: required entries and their transitive references are read-only, while harness-local extras may be removed or excluded. The loop skills (architectural review, news scan, backlog sweep, dogfood smoke, docs refresh) are constants in `teatree.skill_support.demands` — both the owning loop and the cross-cutting supply inventory read them there.

### <a id="detail-8a157a8e0914"></a>Worked examples resolve against the tree

**§11.8 A skill's worked examples resolve against the tree.** An agent skimming a skill cannot tell an illustration from a work item, so an example naming a plausible-but-absent factory symbol reads as a bug to go fix — and unlike a stale import or a stale patch target, nothing mechanical catches it. `quality/skill_symbol_refs` resolves every teatree-shaped reference in `skills/**/*.md` — a `src/teatree/...` path, a repo path under any other top-level directory, a dotted `teatree.<...>` name, a bare module-local `<module>.<SYMBOL>` name, a `from teatree.<mod> import …` clause — against the live tree, and `tests/teatree_quality/test_skill_symbol_refs.py` turns red on the rest. In charter mode it also resolves backtick-quoted package-relative paths through indexed package roots, suffixless Python paths through matching `.py` files, and `src/teatree/` paths through an app's `templates` or `static` directory. Findings are per-reference, so a resolving citation never vouches for a broken one beside it on the same line. A dotted name resolves only through source, never through a bare directory: Python reads any leftover directory as an implicit namespace package, so a retired module's `__pycache__` remains would otherwise vouch for the citation that outlived it — silently, in the permissive direction, and differently in every clone. The bare shape resolves through an index of the modules the tree ships (`src/teatree/**`, `hooks/**`) and is bounded at both ends, because an extractor keyed on shape alone cannot tell a module-local symbol from ordinary attribute access: the head must name one of those modules and the tail must be module-symbol-shaped (`UPPER_SNAKE` or `_private`), which is what keeps `typer.Exit`, `permissions.allow` and `overlay.config` out. Outside `src/teatree/` a path is a citation only when it names a file under a directory that exists — the tree's own top-level names recur in prose (`dev/staging`) and in stand-in namespaces, so that precondition is what lets the guard reach a stale `tests/…` citation without making every illustration red. An illustration that needs a stand-in target uses a namespace the tree has no claim on (`src/acme/...`, `src/<pkg>/...`); a token that is genuinely not an importable name — an entry-point group, a config-section header, a legacy artifact named so it is never re-created — carries a `skill-symbol-ref: <reason>` marker, scoped to its own line or to the fenced block it introduces.

The same resolver reaches two surfaces the markdown walk cannot read. The charter documents an agent loads before any skill (`BLUEPRINT.md`, `AGENTS.md`, `CLAUDE.md`, `docs/blueprint/*.md`) are scanned by `scan_file`; Python docstrings and `#:` attribute comments under `src/teatree/**` and `hooks/**` are scanned by `quality/python_prose_refs`, which decides which lines are prose and masks the rest before handing the source to the same `scan_source`. That second surface is where a `:func:` citation of a function that MOVED modules shipped to `main` and survived a cold review: `--doctest-modules` collects nothing from a module carrying no `>>>`, the comment-density gate exempts docstrings outright, and a reader following the citation finds nothing and cannot tell renamed from moved from deleted. An ordinary `#` comment and a non-docstring string literal stay unscanned — a prompt template names symbols it does not cite. Both surfaces carry a seeded known-set so the walk lands without a tree-wide cleanup first, and each is asserted in BOTH directions: a NEW unresolved reference reds, and a pinned one the scanner no longer reports reds until its entry is deleted, so a stale allowance cannot outlive the citation it covered. Both known-sets live in `quality/known_unresolved_refs.yaml`, read by `quality/ref_baseline` — data rather than a test literal, because the repair has to be mechanical: a pin goes stale for reasons OUTSIDE its own PR.  is the shape — two PRs off a shared base, one seeding a pin while the other rewrote the citation it named; neither `refs/pull/N/merge` contained the other, so both were green alone and `main` was red on six required contexts the moment the second landed, with every open PR inheriting it. `t3 tool ratchet-prune` reports both halves and repairs exactly one of them. The asymmetry is the guard: deleting a pin the scanner no longer reports makes the ratchet strictly TIGHTER, so it is safe to automate, while banking an unresolved reference LOOSENS it — that half is reported and never written, so no repair path can widen the guard it is repairing. `load_baseline` fails loud on a missing or malformed file rather than degrading to an empty set, which would read as "nothing pinned" and satisfy the staleness half vacuously.
