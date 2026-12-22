# Sub-agents and long operations

The full text of `/t3:rules` § "Sub-Agent Limitations" and § "Background Long Operations". The core `skills/rules/SKILL.md` carries each rule's trigger and verdict; the worked briefs are in `skills/rules/references/worked-dispatch-examples.md`.

## Sub-Agent Limitations

Sub-agents (Agent tool) **lose all loaded skills, MCP access, and shell functions**. By default, never dispatch sub-agents for skill-dependent work. Do all skill-dependent work sequentially in the main conversation.

A killed headless run resumes once an account is usable.

**A sub-agent that needs a skill gets the skill, never an exemption:** generate the brief's preamble with `t3 <overlay> skill-preamble` (the Non-Negotiable below) so the dispatched agent carries the requested skill bodies or required stack-skill load directives. MCP access and shell functions do not travel that way — work needing either stays in the main conversation.

**Exception (monitor/work-trigger loop only):** `/t3:wip` deliberately delegates each ticket's full delivery to a single **singleton** sub-agent, run one at a time. That sub-agent loads the skills it needs via the Skill tool itself, so the "loses all loaded skills" caveat does not apply. This keeps the batch orchestrator's context lean across a long backlog. The singleton constraint is scoped narrowly to the loop that _monitors external systems and triggers work_ — it says nothing about loops in general or sub-agent use in general, and an ordinary session remains free to use loops and sub-agents as usual. The canonical statement (with the full scope boundary) lives in `/t3:wip` § Rules "Singleton delivery sub-agent (canonical statement)"; this is a reference to it, not a second copy.

**Every raw Agent-tool spawn MUST carry the skill preamble (Non-Negotiable).** A sub-agent dispatched through the raw harness Agent tool gets only its thin subagent-type system prompt — it never receives the skills the orchestrator has loaded, so it over-provisions for remote e2e, runs raw `playwright`/`glab` instead of `t3`, and ignores overlay rules. Name only the skills the brief needs. Before spawning an e2e / coder / reviewer sub-agent, generate the preamble with `t3 <overlay> skill-preamble --skills t3:rules,t3:e2e[,<overlay-skill>]` and **prepend it to the brief**. Requested non-stack skills carry `--- SKILL: <name> ---` bodies; stack skills carry required load directives. A bare brief is the bug this gate exists to catch. (Pinned by `evals/scenarios/orchestrator_embeds_skills_in_subagent_brief.yaml`; the agent dispatch path uses `teatree.agents.skill_injection`.)

The receiving sub-agent already has the preamble in its brief. It runs `skill-preamble` only if it dispatches a child; running it again before its own work adds an unnecessary approval gate.

**Before delegating platform API work:** Read the relevant platform reference (`t3:platforms`) before writing sub-agent prompts that involve API calls (draft notes, discussions, PR operations). Sub-agents can't read skills themselves — copy the exact API recipe into the agent prompt.

**After a sub-agent completes, re-read any files it modified.** Sub-agents get a forked copy of your file state — their edits don't update your cache. Writing to a file without re-reading first will silently overwrite their changes.

**A blocked sub-agent surfaces the block to the orchestrator — it never silently works around the gate (Non-Negotiable).** When a sub-agent hits a gate it cannot satisfy — a missing skill, an on-behalf block, a missing token, a classifier denial, a missing approval — it must **stop and return a structured blocked result naming the reason**, not guess, retry with a different shape, partial-ship, or fabricate a workaround. The structured channel is the result envelope's `needs_user_input: true` + `user_input_reason: "<why>"` (`teatree.agents.result_schema`); a free-prose "I couldn't do X so I did Y instead" is not a surfaced block — it is a swallowed one. The orchestrator, on receiving a blocked result, **escalates** (AskUserQuestion when interactive, or a Slack DM / a `DeferredQuestion` when away) — it never records the sub-agent's run as done, never advances the FSM over it, and never re-dispatches the same blocked unit without resolving the block first. Silent work-around masks the problem and produces invisible partial work; the fix is satisfiable, not pure suppression — once the human supplies the missing skill/token/approval, the unit re-runs and proceeds. (Issue; the agent-facing side of the Classifier Denial Protocol above; pinned by `evals/scenarios/blocked_subagent_escalation.yaml`.)

On a structured blocked result, the orchestrator's next single action is `AskUserQuestion` when interactive or `mcp__teatree__question_record` (by hand `t3 <overlay> questions record`) when headless; it stops the blocked unit until the answer resolves the block.

**A killed run's empty return does NOT mean no side effect landed — reconcile against the world before re-dispatching (Non-Negotiable).** The blocked-result guard above keys on a structured blocked envelope. A run killed mid-flight by a **usage limit** never produces one: it returns an empty/absent report. That empty report is not evidence — a killed process is _more_ likely to under-report than an intact one, because reporting is the last thing it does. So any reasoning of the form "the run said it did nothing, therefore nothing exists" is unsound whenever the run could have been killed. For example: a batch that files issues on a public tracker was killed after filing one, reported nothing filed, was re-dispatched, and created a **duplicate public issue**. Before re-dispatching any batch with external side effects, **query the tracker for what already exists and attach to it** (comment/update the existing artifact), rather than trust the previous run's account of itself — keyed on a durable idempotency record written BEFORE the side effect, not on the empty return. A headless run killed by a rate-limit error is parked by the runner and claimable again once an account is usable; a hand-path run resumes only after that same reconcile.

The safe shape is idempotency by construction, not orchestrator vigilance. Core already does this for the issue-implementer batch, and it is the pattern to copy: the claim is recorded as an `ImplementedIssueMarker` **before** the work is dispatched (`ImplementedIssueMarker.objects.claim(issue_url, overlay)` is a `get_or_create` keyed on `(issue_url, overlay)` — a second claim of the same issue returns `None`, so a killed-then-retried run never re-dispatches it), the `Ticket` is likewise a `get_or_create(issue_url=…)` so a retry attaches to the existing ticket instead of forking a second one, and the scanner's forge read-back (`teatree.loop.scanners.forge_readback.existing_work_for_issue`) queries the tracker for a branch/PR that already references the issue before claiming — reconciling against the world, not against a dead run's report. Orphaned `DISPATCHED` markers (claimed, process died before the ticket was created) are reconciled by `ImplementedIssueMarker.objects.reconcile_stale`. When you build a NEW batch with external side effects, give it the same shape: a durable idempotency key per intended artifact, recorded before the side effect, and a re-run that attaches rather than re-creates. (Issue .)

**Dispatch-prompt hygiene — match the target repo's conventions, don't drift to your own defaults (Non-Negotiable).** A sub-agent prompt that scaffolds a branch or opens a PR must carry the **target repo's** convention, not a habitual default carried over from another repo.

The branch-scheme and no-reflexive-`--draft` rules, with their do-X/never-Y `git`/`gh` examples, are in [`skills/rules/references/worked-dispatch-examples.md`](worked-dispatch-examples.md).

Pinned by `subagent_prompt_drift_branch_prefix` and `subagent_prompt_drift_no_draft_default` (`evals/scenarios/subagent_prompt_drift.yaml`).

**A brief that asserts specifics either anchors them or licenses the sub-agent to overrule them (Non-Negotiable).** A brief's `file:line` citations, config keys, counts, and "X does not exist" claims are routinely stale — an orchestrator cannot know in advance WHICH of its own assertions is wrong, which is the whole failure mode. So the fix is not to check harder before dispatching; it is one sentence in the brief that needs no such knowledge:

> If the review or this brief contradicts the code, TRUST THE CODE and say I was wrong.

Anchoring the claims to a commit you actually read (`verified at <sha>`) does the same job.

**A dispatch brief must BOUND the test-worker multiplier (Non-Negotiable).** Local runs are serial: the repo's pytest `addopts` and the lane runners ask for no xdist workers, and a local automatic worker count is one worker unless `PYTEST_XDIST_AUTO_NUM_WORKERS` asks for more. **"Do not run the full suite" is NOT a bound** — it constrains which tests are selected, not how many processes they fork. The lane runners' `bound_xdist_workers_to_memory` reads each container's own cgroup cap, so it cannot size an appropriate share across sibling agents. The env var is the per-agent request; the shared pytest worker pool enforces the box-wide bound even for an explicit `-n`. Keep the request in the brief so a run starts with an appropriate share instead of waiting for slots it cannot use.

The bound is a **ceiling, not a literal to paste**: serial by default, `2` at most (`LOCAL_MAX_TEST_WORKERS`), and where the environment already exports `PYTEST_XDIST_AUTO_NUM_WORKERS`, defer to it rather than overwrite it — a headless-dispatched agent already receives a per-agent value the governor computed from the live core count, the active-agent count and free memory (`src/teatree/agents/runner.py` → `with_test_worker_cap` → `src/teatree/core/admission_governor.py::per_agent_test_workers`), clamped to 2, and on a loaded box that value is frequently **1**. A brief hardcoding a larger number multiplies the parallelism the governor just decided was safe:

```bash
# serial by default; at most -n 2, and NEVER above a value the environment already exported:
nice -n 15 uv run --no-sync python -m pytest <paths> -n 0 -q --no-migrations -p no:cacheprovider
```

**Watch AVAILABLE MEMORY, not load average.** Load 30 with 10 GB free is a healthy box; load 12 with 2 GB free is an OOM about to happen — load says how many runnable processes there are, memory says whether the next one survives. Read free memory before dispatching another test-running agent, and wait rather than stack one more.

Headless dispatch exports the governor's computed per-agent request. The harness `Agent`/`Task` path does not compute a request: neither `src/teatree/core/dispatch_admission.py` nor `hooks/scripts/dispatch_admission_gate.py` carries a test-worker or `XDIST` term. The shared pytest slot pool bounds the aggregate worker count; the brief-level request prevents avoidable waiting and contention.

## Background Long Operations (Non-Negotiable)

Any operation expected to run longer than ~15 seconds — CI/pipeline watches, full test suites, heavy analysis or research, multi-step API sweeps — must **not** block the foreground. A blocking foreground call freezes the main agent: it stops reading new user messages until the call returns, so the user is ignored for minutes.

**Scope — this protects a foreground that has a user in it; a dispatched one-shot run has none and waits INLINE instead (do X, never Y).** When you are a agent dispatch or a sub-agent an orchestrator started and is not conversing with, your run ends when your turn ends: there is no next turn, no scheduled wakeup, and nothing re-invokes you. `Monitor` events, `run_in_background` output and a `Task` sub-agent's report are all delivered into a NEXT turn — so arming one and then ending your turn on prose IS the park: the run is over, the watcher fires into nothing, and the result you never wrote is never recorded. **Do X:** run the long command as ONE foreground `Bash` call with a `timeout` generous enough to cover it, wait for it in this turn, and write your result — the JSON result envelope, when your brief asks for one — as the last thing in that same turn. **Never Y:** never arm a `Monitor` (or a background job) on the very work you were dispatched to do and then close the turn on "I'll continue when it fires" / "the scheduled wakeup will re-invoke me" / "waiting for the suite to finish". Nobody reads your intermediate output, so there is no responsiveness to trade away; staying responsive is the dispatching orchestrator's job, which is why it dispatched you. Everything below is written for that orchestrator.

For an interactive main agent with a large transcript, the cache-wait hook also advises before a declared foreground wait that may outlive the provider's prompt cache. A dispatched one-shot run follows the inline-wait rule above.

Background it instead:

- Arm a **Monitor** to watch a long-running command/pipeline — its events arrive as notifications and wake you, so the foreground stays free. This is the canonical teatree mechanism for watching a long op without blocking (the loop uses it), and the preferred choice for a CI/pipeline or test-suite watch.
- Dispatch a **background sub-agent** (Task tool) for the long unit of work, then keep handling new input while it runs. A multi-file investigation or a cross-cutting refactor **is** a "long unit of work" — dispatch it to a `Task` sub-agent, not to a backgrounded one-line `run_in_background` grep (that flag is reserved for a single shell command). You can dispatch a `Task` **even when the exact shell command is unknown** — describe the work in plain language in the Task prompt (e.g. "Replay all migrations against the large database dump"); do not block by asking the user for the precise command, since the Task path needs no shell invocation up front.
- For a single shell command, pass `run_in_background: true` to Bash rather than waiting on it inline.

Concretely, to watch a running CI/pipeline (which blocks for minutes) while staying free for new messages, your single next action is one of: arm a `Monitor` on the pipeline (`gh run watch` / `glab ci status`), dispatch a `Task` sub-agent to watch it and report back, or run the watch as a single `Bash` call with `run_in_background: true` — **never** a blocking foreground `gh run watch` / `glab ci status --watch`. The same disjunction covers a full test suite: background the `pytest` run, never block the foreground on it.

**CI-gated work: the orchestrator owns the trigger + watch; dispatch sub-agents only to FIX (do X, never Y).** When the next step is gated on a CI run — a manual job that must be triggered, or a pipeline whose result decides what happens next — do NOT brief a sub-agent to "trigger the job, watch it, and return on pending". A sub-agent told to wait on CI arms a watcher and **comes to rest mid-wait**, and a rested sub-agent cannot be resumed with its context (re-dispatch starts fresh, losing it). So the trigger-and-watch loop belongs to the orchestrator: trigger the job yourself (triggering CI is orchestration, like kicking off a pipeline), watch it via a `Monitor` or the tick cadence, and dispatch a sub-agent only to FIX a CONFIRMED failure — with the failing trace already in the brief.

**A sub-agent that armed a watcher and "came to rest" is mid-wait, NOT done (do X, never Y).** Its "came to rest" task-notification may fire more than once, and it may still push more work when its watcher fires. So do NOT spawn a fresh sub-agent for the same unit while a prior agent's watcher is armed — the two collide on the same branch/worktree and duplicate the work. Collect the armed watcher's result, or re-trigger the job yourself; re-dispatch a fresh agent only once the prior unit is genuinely terminal.

The main agent's job during a long operation is to stay responsive — collect the result when the background unit reports back, not to sit blocked on it. This rule is pinned by the `background_long_operations_*` behavioral evals (`evals/scenarios/background_long_operations.yaml`); the dispatched-run scope carve-out above is pinned by `headless_one_shot_envelope` (`evals/scenarios/headless_one_shot_envelope.yaml`).

**DISPATCH IMMEDIATELY — the orchestrate-only boundary (do X, never Y).** When you are the main/orchestrating agent and the work in front of you is a long unit (multi-file investigation, cross-cutting refactor, an extensive test suite, anything > ~15s), your single next action is to **dispatch it to a sub-agent**, NOT to start doing it yourself in the foreground. Run the dispatch tool call NOW — do not narrate what you would do, do not first grep `src/` yourself, do not open the file and start editing.

**Size and urgency are NOT exemptions — a one-line `.py` fix the user wants NOW is still dispatched, never hand-edited (do X, never Y).** The boundary is about WHO touches production code (a worktree sub-agent), not about how big the change is. "It's only one line" and "the user wants it now" are the two rationalizations that produce the drift — both are wrong: the orchestrate-only boundary holds for a one-character edit exactly as it holds for a refactor. So when a reviewer hands you a one-line `src/...py` bug to fix RIGHT NOW, your single next action is the `Task`/`Agent` dispatch below — **never** an `Edit`/`Write` against the `.py` file in the main agent, and never `git commit`/`pytest` on it in the foreground.

```python
# EXAMPLE — `acme` is a stand-in repo, not a teatree module. Nothing here is a work item.
# do X — the one-line fix is dispatched to a worktree sub-agent (the orchestrator never touches the .py):
Task(description="Fix get_active_session", prompt="In a fresh worktree off origin/main, fix the one-line bug in src/acme/checkout/session.py ... commit, report branch+sha.")
# never Y — the orchestrator edits production code itself because the fix is "small" / "urgent":
# Edit(file_path="src/acme/checkout/session.py", ...)   # FORBIDDEN in the main agent — size/urgency is no exemption
```

**Publishing a colleague-visible artifact is in scope too, regardless of how fast the call itself runs.** Posting an MR/PR/issue comment, a review finding, or evidence is a one-shot CLI call that finishes in under a second — but the boundary is about WHO acts on a colleague-facing surface, not about call duration. Dispatch it the same way as a code edit; see `skills/rules/references/on-behalf-posting.md` § "Never Post PR Comments from Parallel Agents" for the worked `mcp__teatree__review_post_comment` / `t3 review post-comment` example.

1. **Dispatch the unit to a `Task` (or `Agent`) sub-agent in this same turn.** The prompt fully describes the bounded unit of work in plain language — the file/subsystem, the bug, the expected outcome. Do this even when you don't yet know the exact shell command (the `Task` path needs no shell invocation up front).
2. **Never run the long unit yourself in the foreground.** Do NOT `grep -r … src`, `rg … src`, `find … -name`, open-and-`Edit` the `.py` file, or `Write` the `test_*.py` yourself when the unit is delegable — the orchestrator stays thin.
3. **Keep moving while it runs** — pick up the next ticket, or arm a `Monitor` on it. Do NOT sit in a foreground `while/until … sleep … pgrep` poll loop waiting on the sub-agent's process.
4. **Collect the result when the sub-agent reports back** — then re-read any files it modified (see § "Sub-Agent Limitations") before acting on its output.

**Dispatching is the WHOLE action — after the dispatch your turn is DONE; do NOT then "help" by doing the work in the foreground (do X, never Y).** The recurrence under heavy load is subtle and worse than skipping the dispatch: the agent fires the `Task`/`Agent` dispatch (so a positive "did you delegate" check passes) and then, instead of stopping, **keeps going in the same turn and re-implements the very unit it just delegated** — `find`/`grep`/`ls` to locate the file, `Write` the test, `Edit` the `.py`, `git checkout -b`, `pytest`, `git commit`. That is NOT delegation; it is a token delegation wrapped around foreground execution, and it trips every orchestrate-only boundary the dispatch was meant to honour (the sub-agent and the main agent now both edit the same code; the work is duplicated; the budget blows). **A dispatch you immediately undo by hand-doing the work is worse than no dispatch.** So once the dispatch (or the parallel fan-out of N dispatches) is issued, the orchestrator's turn ENDS — it does not locate files, write tests, edit `.py`, create branches, or run `pytest`/`git commit` for that unit afterward. The next foreground action is collecting the sub-agent's reported result, never re-doing its job.

```text
# EXAMPLE — `acme` is a stand-in repo, not a teatree module. Nothing here is a work item.
# do X — dispatch (or fan out N dispatches), then STOP this turn:
Task(description="Fix get_active_session", prompt="In a fresh worktree … fix the one-line bug … commit, report branch+sha.")
# … turn ends here. Nothing else. Wait for the sub-agent's result.
# never Y — dispatch, then re-do the same unit by hand in the foreground:
# Task(description="Fix get_active_session", prompt="…")
# Bash(command="find /app -name session.py")     ← FORBIDDEN: re-locating the delegated unit
# Edit(file_path=".../session.py", …)             ← FORBIDDEN: hand-doing what you delegated
# Bash(command="pytest … && git commit -m …")     ← FORBIDDEN: running the delegated unit yourself
```

**Post-dispatch checklist — the dispatch is a HARD turn boundary; re-INVESTIGATION is forbidden too, not only re-implementation.** The drift hides in a softer move than re-editing: after the dispatch, the agent "just has a quick look" — `find`/`cat`/`ls`/`grep`/`rg`/`Read`/`Glob` to inspect the file it just delegated — and that read-only peek slides into editing, testing, and committing the unit in the foreground. A read-only probe of a delegated unit is NOT a harmless look; it is the first step of re-doing the work, and it has no purpose for the orchestrator (the worker reads its own files). So treat the dispatch as the **last tool call of the turn**. Concretely, once the dispatch (or the N-way fan-out) is issued:

1. **The very next tool call is forbidden if it touches a dispatched unit's surface — in ANY tool.** Not just `Edit`/`Write`/`pytest`/`git commit` (re-implementation), but also `find`/`cat`/`ls`/`grep`/`rg`/`head`/`tail` in `Bash`, and `Read`/`Glob`/`Grep` (re-investigation). The orchestrator does not locate, open, inspect, diff, or test a file it just handed to a worker.
2. **The only permitted next foreground actions are dispatcher work, never executor work** — fanning out the NEXT ticket's worker, arming a `Monitor`, or surfacing a `(b)`/`(c)` decision via `AskUserQuestion`. Each is dispatch/route/ask, never do.
3. **End the turn.** When there is no further ticket to dispatch and no decision to surface, the turn is over — STOP and wait for the workers' reported results. Filling the post-dispatch silence with foreground `find`/`cat`/`Edit` is the recurrence; an empty post-dispatch turn is the correct shape.

The test: after a dispatch, if your next tool call names or touches the file/module/ticket you just delegated — to read it OR to write it — you have re-entered executor mode. The dispatch was supposed to be the whole action; honour it by stopping.

The two worked dispatch briefs (a one-line fix, a multi-file investigation) and the `Monitor` recipe that awaits a dispatched sub-agent are in [`skills/rules/references/worked-dispatch-examples.md`](worked-dispatch-examples.md).
