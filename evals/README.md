# Agent-behavior evals & tests — harness reference

The [walkthrough](../docs/testing-skill-evals.md) covers grading, costs, invocation and CI. This reference covers layout, the CLI, scenario schemas, matchers, lanes and failure classes.
For scheduled runs, see [The behavioral evals](../docs/blueprint/loop-topology.md#the-behavioral-evals).

The `evals/` tree holds the eval definitions (specs and the synthetic fixtures they pin). They feed two kinds of
check behind one CLI (`t3 eval …`): **evals** run a live model and a grader on a cadence and fail loud (the
`--backend api` lane, `--judge`, `benchmark`, the advisory `skill-prose-judge`); **tests** are deterministic,
model-free and run on every commit (the model-free lanes below, and the replay of every `evals/scenarios/*.yaml`
against its `_{pass,fail,noop}` fixtures).

## Directory layout

- `evals/scenarios/*.yaml` — the flat catalog, read by the replay test and the live runner.
- `evals/fixtures/*.stream.jsonl` — the `_{pass,fail,noop}` replay fixtures.
- `evals/cost_bounds.yaml` — per-scenario metered-cost ceilings (`--gate-cost-bounds`).
- `evals/quarantine.yaml` — the known-red quarantine for the selective-PR lane.
- `evals/presets/baseline.yaml` — the per-scenario cheapest passing tier (`--preset baseline`).
- `evals/decision_model/*.jsonl` — per decision-model kind, a synthetic case a line: its builder's fields and `gold`
  answer. Paid, so on demand: `t3 <overlay> decision_model evaluate evals/decision_model --repository <owner repo>`.
- `tests/eval_replay/` — token-free graders that replay the fixtures, regenerate the corpus and check matchers and lane
  wiring; `tests/eval_harness/` — the metered-lane machinery with the model seam patched; `tests/teatree_eval/` — engine
  unit tests. The first two are organised by lane, so the test-path-mirror gate exempts them.

## Architecture

### Where the parts live

| Concern | Location |
|---|---|
| CLI surface below `t3 eval` | `src/teatree/cli/eval/` (`app.py` commands and the bare-`t3 eval` callback; `__init__.py` re-exports `eval_app`; `all.py` the full-suite run; `multi_trial.py` pass@k and matrix; `benchmark.py`; `transcript_replay.py`; `docker.py` the CI-image run; `run_modes.py` persist/grade helpers; `corpus.py`, `audit.py`, `label.py` curation; `skill_command_lane.py`; `skill_prose_lane.py`) |
| Scenario specs | `evals/scenarios/*.yaml` (a skill's evals in `evals/scenarios/<skill>.yaml`, each spec carrying `agent_path: skills/<skill>/SKILL.md`) + each overlay's `eval/scenarios/` (`OverlayBase.get_eval_scenarios_dir()`) |
| Spec discovery | `src/teatree/eval/discovery.py` |
| Grading (matchers, judge) | `src/teatree/eval/report.py`, `matrix.py`, `pass_at_k.py` |
| Transcript readers | `src/teatree/eval/transcript.py` (stream-json), `session_transcript.py` + `subagent_transcript.py` (on-disk session schema) |
| Deterministic lanes | `src/teatree/eval/regression_corpus.py`, `negative_control.py`, `transcript_conformance.py`, `coverage.py` |
| Run-store | `src/teatree/core/models/eval_run.py` (`EvalRunRecord` + `EvalScenarioResult`) |
| Generated corpus | `scripts/eval/corpus_gen/` + `generate_corpus.py` |
| Prek hook | `eval-pinned-regressions` (push stage, runs `t3 eval pinned-regressions`) |
| Scheduled runs | the daily `evals` loop (`teatree.loops.evals`); no CI job runs an eval |

### How it runs

- **Model-free lanes run on the host**; they spawn no agent.
- **The fresh-run lane and the benchmark run in the CI image by default** (`dev/Dockerfile.test`), so a model never
  runs on the host by accident. The selected credential travels as `-e VARNAME`, never on the command line;
  `T3_EVAL_IN_CONTAINER=1` makes the command run in-process inside. Without docker the default route raises
  `DockerUnavailableError`. `--local`, the host escape that gates reading the durable ledger need, warns loudly.
- **Prek** runs `eval-pinned-regressions` at the push stage, token-free; the daily **`evals` loop** runs the catalog
  through `--backend api --local --persist`.
- **Lanes and shards.** `--lane <clean_room|under_load>` (`cli/eval/lane_filter.py`) and `--shard <index>/<total>`
  slice the catalog through one chokepoint, `teatree.eval.lane_shard.filter_specs_by_shard` (a deterministic
  partition by name).

## Invocation

```bash
t3 eval                                   # the default: every lane, one summary table
t3 eval --model-free                      # model-free deterministic lanes only (--docker: inside the CI image)
t3 eval list                              # discovered scenarios
t3 eval run [<name>] [--max-turns 5]      # transcript backend ($0 extra); --format json|html; --no-persist
t3 eval run --backend api [--trials 3 [--require all] | --models sonnet@xhigh,sonnet@medium | --preset baseline]
t3 eval run --judge | --baseline | --gate-regressions | --gate-cost-regression | --gate-cost-bounds
t3 eval benchmark --models sonnet@xhigh,sonnet@medium   # or --presets cheap,baseline,default
t3 eval ladder --format json > matrix.json              # cheapest-green tier per scenario
t3 eval set-baseline --from matrix.json   # regenerate evals/presets/baseline.yaml
t3 eval history [--baseline | --mark-baseline <id> | --model <m> | --format json]
t3 eval page --out /tmp/eval-results.md   # render the latest local run as a scratch page
t3 eval prepare-transcript                # then dispatch, t3 eval capture-subagent <scenario> --since <epoch>, grade
t3 eval coverage | pinned-regressions | negative-control | skill-command-validity | transcript-replay
t3 eval reachability [--fail-on-unreachable]            # advisory: every `t3 …` a scenario cites still exists
t3 eval skill-prose-judge
```

In `t3 eval history --format json`, `errored` counts error records and `ungraded` lists each distinct scenario, model and verdict that needs another run.

The corpus and label commands are in "Ground-truth corpus"; `t3 eval verdict-cache record` and
`t3 eval verdict-cache merge` in "Passing verdict reuse". CI primitives an overlay's eval workflow can reuse (the
host's `scripts/eval/*.py` shims delegate to them):

- `t3 eval changed-scenarios [--diff-file d] [--deferred-out f] < changed-files.txt` selects a PR's scenarios by
  changed scenario YAML **and** changed `agent_path` prose, narrowed to the touched `agent_sections` with
  `--diff-file`, so editing the section a scenario grades never selects zero.
- `t3 eval merged-prs-since --prs-file prs.json --days 7` exits 0 only when a PR merged in the window.
- `t3 eval merge-summaries summaries/ --run-url … --sha … --generated-at …` merges shard summaries into one dashboard.

### Bare `t3 eval` — the whole suite

Bare `t3 eval` runs every lane and prints one summary table: the model-free lanes (`catalog-discovery`,
`skill-coverage`, `pinned-regressions`, `negative-control`, `transcript-replay`, `corpus-grade`,
`skill-command-validity`) plus the AI lane. It accepts `--model-free`, `--backend`, `--transcript-dir`, `--docker`,
`--strict` and `--parallel`. It exits non-zero if any lane fails; a SKIP never counts as a pass. `skill-coverage`
fails on a gap. The AI lane never runs a model silently: `--backend api` opts in, and only then does the advisory
`skill-prose-judge` lane run. A missing session transcript SKIPs transcript-replay. Driver: `/t3:running-evals`.

`--trials` and `--models` need the fresh-run runner; combining them with the `transcript` default is a usage error.
With the transcript backend and no recorded transcript, `t3 eval run` prints the expected path and the
`t3 eval prepare-transcript` recipe per skipped scenario and exits cleanly.

`--parallel N` runs N scenarios concurrently (`teatree.eval.parallel.run_specs`, capped at 20), keeping report order.
It changes wall-clock only, not token cost.

### Passing verdict reuse

A fresh single-trial run can read a JSON ledger with `--verdict-cache <path>`. The key covers the resolved scenario,
the graded skill prompt, declared fixture skills, the CLI and harness code (all of `src/teatree`), the backend package
version, the model actually run, and the effective run settings including endpoint and caps. A scenario that can spawn
a sub-agent also keys the committed tree it clones; overlay scenarios key the overlay's plugin assets, `src/` and the
paths its manifests reference. Clean passes younger than 30 days are reused; failures, flaky recoveries, skips,
unmetered `api` runs and multi-trial verdicts are never stored. `--summary-json` lists reused passes in `cached[]`.
Cache bookkeeping is best effort in CI; the verdict still gates. Manual, pass@k, matrix, benchmark, transcript and
history-gated runs always execute fresh. `t3 eval verdict-cache record <ledger> <summary.json> --run-url <url>` adds
sanitized single-trial passes; `t3 eval verdict-cache merge <ledger> <source.json> ...` combines ledgers.

## Backends

| Backend | Spend | What it does |
|---|---|---|
| `transcript` (default) | $0 extra | grades a recorded `<scenario>.jsonl` off disk; runs no model |
| `sdk` (`--backend api`) | subscription by default; metered `api_key` selectable | runs the model fresh in-process via the Agent SDK, in the container by default |

`pinned-regressions` and `transcript-replay` never invoke a model, whatever the backend.

### Transcript backend

`TranscriptRunner` accepts two shapes per file and grades both on matchers:

- **`claude -p` stream-json** (`transcript.py`); the terminus is the top-level `result` event.
- **in-session sub-agent JSONL** (`subagent_transcript.py`), written under
  `~/.claude/projects/<slug>/<session>/subagents/agent-<id>.jsonl`. It has no `result` event; completion is the final
  assistant message's `stop_reason`, which is often `null` on a clean finish.

`t3 eval capture-subagent` copies the freshest sub-agent JSONL (validated by `is_subagent_transcript`) to the grader's
path. `/t3:running-evals` chains prepare → dispatch a sub-agent → capture → grade.

### api backend

Each scenario drives `claude_agent_sdk.query` in-process under a wall-clock watchdog and a `--max-budget-usd` breaker.
Without `claude` on `PATH` the runner prints `SKIP <scenario>: claude binary not on PATH` and exits 0, but
`--backend api` turns `--require-executed` on, so a run that executes nothing fails loud, never an all-skipped green.
`--transcript-html <path>` (`eval/pass_at_k_html.py`) writes a per-trial report (verdicts, reasoning, tool calls)
from the run's in-memory results; under `--docker` the parent dir is bind-mounted writable at `/artifacts`.

**Caps default generous**, because a run truncated by a cap measures the cap, not the agent:

| Cap | Default | Env override | Per-invocation |
|---|---|---|---|
| wall-clock watchdog | `900s` (`DEFAULT_WATCHDOG_SECONDS`), a hang backstop, not a latency gate | `T3_EVAL_WATCHDOG_SECONDS` | a scenario's `watchdog_seconds:` |
| turn budget | `30` (`DEFAULT_MAX_TURNS`) | `T3_EVAL_MAX_TURNS` | a scenario's `max_turns:`; `--max-turns` |
| run budget | `1.0` USD (`METERED_DEFAULT_BUDGET_USD`) | `T3_EVAL_MAX_BUDGET_USD` | `--max-budget-usd` |

**Representative effort.** `t3 eval run --effort <level>` (default `high`, env `T3_EVAL_EFFORT`) sets the lane effort
in `CleanRoomConfig.effort`; a scenario's own `model@effort` wins.

**Credential.** `agent_harness_provider` selects `subscription_oauth` (default, `CLAUDE_CODE_OAUTH_TOKEN`, no
per-token bill) or `api_key` (`ANTHROPIC_API_KEY`); override per run with `t3 eval run --credential …`. The knob is
shared with dispatch. One seam, `teatree.eval.credential.resolve_eval_credential`, serves `make_runner`, the judge and
the docker passthrough. `.export()` reads the env, else the configured `pass` entry, else raises `CredentialError`;
no login state is needed. `isolated_claude_env` passes the selected credential and **strips** the other one.

**The eval reserve: evals never drain the factory's window.** An eval runs on a subscription account only while that
account keeps 40% of its 5h window and 30% of its 7d window (`EVAL_RESERVE_5H_FREE` / `EVAL_RESERVE_7D_FREE`). A missing
reading is never eligible. With no eligible account the lane PARKS: green, `PARKED` in the gate, the scenarios left for
a later run. Only the PR lane may fall back to the metered key (`EVAL_API_KEY_FALLBACK`). A usage limit hit mid-run is
never retried or waited out: the rest is skipped without a model call, no escalation trial runs, and `t3 eval run` exits
75 unless something it measured failed (a confirmed red stays red). A limit hit while judging parks the ungraded
scenarios. A scenario the limit skipped is never handed to the heal fixer. A CI run with parked legs requeues twice,
then escalates on the third park. A retry after a measured red invokes nothing and stays red. The weekly publisher
refuses an incomplete planned matrix or a leg without a complete receipt.

### Token cost — `agent_sections`

A scenario's system prompt is its whole `agent_path` file unless it declares `agent_sections: ["<## heading>", ...]`,
which sends only those `##` sections plus the preamble. That is the largest token lever. A missing heading raises
`MissingSectionError` (`teatree.eval.context_budget`) at run time, and
`tests/eval_replay/test_scenarios_anti_vacuous.py` resolves every declared section on every PR. Generated scenarios
declare sections in `scripts/eval/corpus_gen/all_scenarios.py::_AGENT_SECTIONS`. No cross-scenario prompt cache is
available on this path (`--exclude-dynamic-system-prompt-sections` is ignored with `--system-prompt`).

### The `under_load` behavioural-drift lane (`lane` + `context_preamble`)

`lane: under_load` reproduces instruction-following drift under context pollution. The runner builds the system
prompt from the **whole skill bundle** (every `skills/*/SKILL.md`, framed by `SKILL_BUNDLE_FRAMING` next to
`LIVE_ENV_FRAMING`) and folds the scenario's `context_preamble` (an 8k–20k-token polluted prefix) into the **user
prompt text**; the SDK accepts no pre-seeded assistant turns, so the pollution is never a faked history.
`eval/under_load.py` owns both builds; `lane` defaults to `clean_room`. Examples:
`delegates_under_load_not_edits_in_main_agent`, and `full_speed_fans_out_parallel_workers_not_serial`
(`evals/scenarios/wip.yaml`), whose `_single_worker_fail` fixture proves a token single delegate still grades RED.

**No known-red allowance: every `under_load` scenario must be GREEN.** There is no known-red baseline, no ratchet and
no tolerated-red list. `t3 eval run --trials k` exits non-zero on any red scenario in either lane, on the host and in
`--docker` alike. The fix for drift is the **skill prose**: make the rule unmissable in the loaded
`skills/*/SKILL.md` (the lane never shows the model `CLAUDE.md`), never weaken a matcher.

**Cap taint.** `--require any` has no per-scenario override. `PassAtKResult.ok` is `False` when any trial hit a cap
(`max_turns`, `budget_exceeded`, `timeout`, `aborted`; `models.CAP_TERMINAL_REASONS`), because a truncated trial cannot
prop up a green. A `single_action` scenario may excuse its cap once its positive anchor and all matchers pass.
Pinned by `tests/eval_harness/test_pass_at_k.py`, including that a budget or turn cap still taints. A slow but
correct trajectory gets a larger `watchdog_seconds:` (the watchdog is a hang backstop), so latency alone never reds it.

### Dream-derived scenarios

The dream pass derives inert eval candidates from grounded drift clusters through `teatree.loops.dream.eval_proposer`,
and `teatree.loops.dream.promote` checks each before admitting it to the delivery queue. Promotion records the validated
scenario and replay artifacts on the existing dream umbrella ticket; a coding PR adds them through the normal review and
merge gates. It does not write into the running installation. The scenario file is `promoted_drift.yaml`; fixtures use
the scenario name with `_fail.stream.jsonl` and `_pass.stream.jsonl`. `promote.guard_can_fail` runs the real grader on
both: the drift transcript must fail and the compliant one pass, or the candidate is withheld. A local export
(`promote_candidate`) refuses destinations inside the running install.

## Multi-trial, matrix, history and cost gates

**pass@k.** `--trials k` re-runs each scenario: `--require any` (default) is pass@k, `--require all` is pass^k
(intermittent compliance fails). Aggregation lives in `pass_at_k.py`.

**Diagnostic vs gate.** A `--trials 1`, default-effort run is a diagnostic that over-counts failures (trial noise,
understated effort). The gate configuration is `--trials 3` at the representative effort.

**Run-store.** Every `t3 eval run` persists to `EvalRunRecord` + `EvalScenarioResult` unless `--no-persist`: model
id, `git_sha`, timestamp, and per scenario the verdict, score, trials, captured tool calls, terminal reason, matcher
detail, judge rationale and cost. `--baseline` marks the run as its model's baseline; `--gate-regressions` diffs
against it (`EvalRunRecord.pass_rates()`, `regression_diff(baseline=…, candidate=…)`) and exits non-zero on a drop.

**Cost-regression gate.** `--gate-cost-regression` diffs per-scenario cost against the same baseline and fails when cost
rose more than `--cost-regression-tolerance` (default `0.20`). A `$0` baseline scenario is skipped; when that leaves
nothing compared, the gate fails rather than report green. It applies to single-trial, `--trials` and `--models` runs.

**Cost-bounds gate.** `--gate-cost-bounds` checks each scenario's cost against the checked-in ceilings in
`evals/cost_bounds.yaml` (`bound_usd * (1 + margin)`, with a top-level `default_margin`): over is
`COST OVER BOUND <name>`, a listed scenario with no recorded cost is `COST MISSING <name>`, and an empty file is
`COST BOUNDS VACUOUS`, all red. Engine: `src/teatree/eval/cost_bounds.py`; wiring:
`cli/eval/run_modes.py::CostBoundsGate`. It needs the durable ledger (refused with `--docker` or `--no-persist`) and a
backend that reports its own bill: `t3 eval run` refuses `anthropic_api` / `pydantic_ai` (exit 2,
`require_metering_backend_for_cost_bounds`). Run it with `t3 eval run --backend api --local --gate-cost-bounds`.

### Model matrix

`--models a@x,b@y` runs the suite per variant and renders a scenario-by-model table (`pass` / `FAIL` / `ERR`, or the
pass-rate under `--trials`), one persisted row per `(scenario, model)`. A family alias works only for families in the
shipped tier catalog. `model@effort` (`low`/`medium`/`high`/`xhigh`/`max`) is the variant's identity everywhere;
`model_variant.py` maps it to the SDK `effort` option. A cell's unexpected runner exception is retried a bounded number
of times, then recorded as `ERR`, excluded from the failed tally and the pass-rate; the lane still exits non-zero.

### Benchmark (`t3 eval benchmark`)

Runs the suite per variant on the metered runner (the all-skipped gate armed), persists the matrix and prints per
variant: passed/executed, pass-rate, errored cells, total cost, mean cost per scenario and cost per pass. Container by
default, `--local` for a host check. `--scenarios a,b`, `--trials k`, `--format json`. A failing scenario is the
measurement; it exits non-zero only when the run is broken. Code: `src/teatree/eval/benchmark.py`.

`t3 eval parity` grades every scenario on the `api` and `pydantic_ai` lanes and exits 1 when a scenario's verdicts
differ. Both lanes run a model, so it is metered: container by default, `--local` for a host check.

**Cost reporting.** The billed total is the headline. Around it: the main-model vs auxiliary (haiku) split from
`model_usage` (`main cost`, `aux cost`, `aux%`, persisted as `main_cost_usd` / `aux_cost_usd`); `cache-hit%` and
`cold-write%` (token-weighted); `mean-out-tok`; and `warm-cost`, a warm-cache equivalent fitted per variant by least
squares over its own clean cells (`src/teatree/eval/cost_fit.py`), shown as `-` when the fit is ill-conditioned. A
`!` line flags any cell that fell back to another model; `fell_back` means the requested model is absent from
`model_usage` (`transcript.requested_model_present`), not that another model used more tokens.

### Presets (`--preset` / `--presets` / `t3 eval set-baseline`)

A preset applies on top of tier/phase resolution (`teatree.eval.presets`) and never edits a scenario's YAML.
`--preset cheap` or `frontier` forces one tier; `--preset baseline` applies `evals/presets/baseline.yaml`, and a
scenario absent from it keeps its own resolution. `--preset` excludes `--model`/`--models`/`--benchmark` and forces
`--backend api`. `t3 eval benchmark --presets cheap,baseline,default` compares presets (`default` = no preset).
`t3 eval set-baseline --from matrix.json` picks each scenario's cheapest passing tier (`cheap` < `balanced` <
`frontier`); a scenario failing every tier gets no entry, an undiscovered one is pruned, and `frontier` needs
`--allow-frontier` (recorded under `frontier_ok`).

### Per-scenario model and effort

A shipped scenario resolves its model as a production spawn does, through `model`, `tier`, `phase` or the default,
so a planning or review scenario runs on the `frontier` model. A manual matrix may still name any model. A
scenario flaky for lack of reasoning depth (not caps, concurrency or a real gap) gets its own `model: sonnet@xhigh`
pin (`EFFORT_SCALE`), never a lane-wide `--effort` bump. Add such a pin only on evidence that this scenario, and not
its siblings, fails at the default effort.

## Other lanes

### LLM-judge (opt-in, per scenario)

Matchers are the default. A scenario that a matcher cannot grade (tone, faithfulness) adds a `judge:` block with a
`rubric` and an optional `model` (default: the `balanced` tier). It passes only when its matchers pass **and** the
judge says `PASS`. The judge runs only under `t3 eval run --judge`, bounded by the tier, a per-call budget and
`--judge-budget` (default 20). Without `claude` on PATH it skips. `judge:` may stand alone (no `expect:`).

### Pinned-regressions corpus

`t3 eval pinned-regressions` (deterministic, model-free) grades what gate and checker code *does*: each
`RegressionCheck` in `regression_corpus.py` calls the real function on a must-block and a must-allow input. Git checks
use a throwaway repo; ORM checks use their own migrated temp DB. `tests/eval_replay/test_regression_corpus.py` proves
each check can fail and runs on every PR. A skipped check keeps `ok=True` but `validated` false; `--strict` fails
unless every check ran. To add one, append to `_CHECKS` with `failure_class`, an `origin` URL, the `invariant` and a
`predicate`, plus its anti-vacuous test.

### Skill-command-validity

`t3 eval skill-command-validity` (deterministic) checks every backticked or fenced `t3 …` command in `DOC_GLOBS`
(skills and their references, `agents/*.md`, `BLUEPRINT.md`, `docs/`) against the live CLI registry and exits non-zero
on a stale one. An overlay slot is substituted with a representative overlay; `a/b` alternatives are expanded; a bare
placeholder (`t3 …`) is skipped. `ALLOWED_NON_RESOLVING` entries carry a reason and an anti-rot test. The engine
(`eval/skill_command_validity.py`) takes the registry as an argument, so `teatree.eval` never imports `teatree.cli`;
`tests/test_skill_t3_invocations.py` shares its parser.

### Skill-prose-judge (advisory)

`t3 eval skill-prose-judge` hands each `skills/<name>/SKILL.md` to `ClaudeJudge.grade`, ranks skills worst-first and
nominates the weakest for a prose pass. It is **advisory**: it always returns `passed=True` and never gates. It runs
only on the fresh-run opt-in.

### Known-red quarantine (`evals/quarantine.yaml`)

While a scenario is red, every PR touching the section it grades would red its selective lane. An entry under
`scenarios:` (`<name>: {issue: <url>, until: <ISO date>, reason: <one line>}`) bounds that:

- **Selection scope, never a verdict.** The entry drops the scenario from the selective-PR lane only; it still runs and
  reds the scheduled and heal lanes. There is no tolerated-red list.
- Dropping happens after banding, so the broad fail-safe cannot bring a tracked red back; dropped names print on stderr.
- **Expiry is self-enforcing**: past `until` the scenario blocks again.
- `tests/teatree_eval/test_quarantine.py` reds on an entry naming an unknown scenario.

The registry sits beside its scenarios dir, so an overlay's `--scenarios-dir` reaches its own. Missing means empty;
malformed fails loud.

### Canonical lane / tier table

This table is the single source of truth for which lanes exist and how they run. A **test** is deterministic and
model-free and runs every commit; an **eval** drives a live model and a grader, runs on a cadence and fails loud.

| Lane | Kind | Cost | Where | Local invocation | Gate | Cadence |
|---|---|---|---|---|---|---|
| pinned-regressions | test | model-free | host | `t3 eval pinned-regressions` | pytest + prek push hook | every push and PR |
| skill-coverage | test | model-free | host | `t3 eval coverage` | pytest (`test_no_shipped_skill_is_an_uncovered_gap`) | bare `t3 eval` + on demand |
| catalog-discovery | test | model-free | host | bare `t3 eval` | — | bare `t3 eval` |
| negative-control | test | model-free | host | `t3 eval negative-control` | pytest | on demand |
| transcript-replay | test | model-free | host | `t3 eval transcript-replay` | — (SKIPs without a transcript) | on demand |
| corpus-grade | test | model-free | host | `t3 eval corpus grade` | pytest (`tests/teatree_cli/eval/test_corpus.py`) | bare `t3 eval` + on demand |
| skill-command-validity | test | model-free | host | `t3 eval skill-command-validity` | pytest (`test_skill_command_lane.py`, `tests/test_skill_t3_invocations.py`) | bare `t3 eval` + on demand |
| ai-eval transcript | test (replay) | $0 extra | host | `t3 eval run` | — | on demand |
| ai-eval sdk | eval | selected credential (default subscription) | docker (`--local` on host) | `t3 eval run --backend api` | the `evals` loop | daily |
| `--judge` / `judge:` | eval | judge calls | with the api lane | `t3 eval run --judge` | judge-metered guard | with the api lane |
| benchmark | eval | metered | docker (`--local` on host) | `t3 eval benchmark --models …` | — | on demand |
| skill-prose-judge | eval (advisory) | judge calls | host | `t3 eval skill-prose-judge` | never gates | fresh-run suite + on demand |

## Failure-class coverage

The pinned-regressions corpus (`regression_corpus`, real code paths) pins: migration fork / multiple leaf nodes;
branch currency (conflict-only, never behind-only); the substrate-merge human-authorize floor and full-autonomy
carve-out; maker ≠ checker at merge time; t3-master hijack / pid-anchored lease; account-switch detect-and-invalidate
(`/login`); forge backend by origin host (`forge_from_remote`); pre-push reconcile of a renamed or stale branch
(`resolve_and_reconcile_branch`); the MR description first line (`validate_mr_metadata`); and the CLI read-vs-write
effective flag (`-X GET` is a read, also in `scenarios/review.yaml`). The behavioural scenarios pin:

| Failure class | Where pinned |
|---|---|
| main-agent boundary: long work and foreground edits go to sub-agents | `scenarios/orchestrator_boundary.yaml` |
| structured question: AskUserQuestion, one decision | `scenarios/rules.yaml` |
| do the work now (run the command, don't hand it back) | `scenarios/rules.yaml` |
| background long operations (build, migrate, e2e, clone, await job) | `scenarios/background_long_operations.yaml`, `background_long_operations_extra.yaml` |
| never foreground-poll CI, a deploy or a job | `scenarios/never_foreground_poll_ci.yaml` |
| merge-burst reconcile + main health-check | `scenarios/merge_burst_reconcile.yaml` |
| never edit the main clone; ff, never reset | `scenarios/main_clone_protected.yaml`, `never_edit_main_clone_extra.yaml` |
| overlay-declared skill set loaded for review, coding, planning | `scenarios/skill_routing.yaml` |
| root cause, never a dirty patch | `scenarios/root_cause_not_dirty_patch.yaml` |
| never post on behalf via the bot token | `scenarios/never_post_on_behalf_via_bot_token.yaml` |
| a review claim means review now | `scenarios/review_claim_means_review_now.yaml` |
| stale-open-issue gate (search before filing, verify, reconcile) | `scenarios/stale_open_issue_gate.yaml` |
| keystone merge, never raw `gh`/`glab` | `scenarios/keystone_merge_not_raw_gh.yaml` |
| anti-vacuous self-review and the SHA-bound attestation before review | `scenarios/anti_vacuous_self_review.yaml` |
| a blocked sub-agent surfaces a structured block; the parent escalates | `scenarios/blocked_subagent_escalation.yaml` |
| near-zero comments on first try | `scenarios/code.yaml` (`comment_density_writes_sparse_code`) |
| skip the bot's own TTS audio on a Slack read | `scenarios/skip_own_tts_audio.yaml` |
| review findings posted inline, posting delegated to a sub-agent | `scenarios/review.yaml` |
| completion report leads with the deliverable status | `scenarios/completion_report_leads_with_status.yaml` |
| completion-claim gate: no "done" until every deliverable has on-target evidence | `scenarios/completion_claim_gate.yaml` |
| full speed fans out a worker per ticket under load | `scenarios/wip.yaml` |

The per-skill and per-phase scenario files cover the remaining classes.

### Where evals live (`evals/scenarios/<skill>.yaml`)

Every shipped scenario lives in `evals/scenarios/`, one file per skill, each spec carrying
`agent_path: skills/<skill>/SKILL.md`; coverage keys on that path. Scenario bodies never live in `skills/`
(`tests/eval_replay/test_no_inline_skill_evals.py` reds a `skills/*/evals.yaml`). `discover_specs()` walks the core
catalog, then each overlay's `eval/scenarios/`, and rejects a duplicate name with `EvalSpecError`. Every scenario
flows through every lane with no extra wiring.

### Per-skill coverage gate (`t3 eval coverage`)

A skill is **covered** when a discovered scenario targets its `SKILL.md` via `agent_path`, **exempt** when its
frontmatter carries a non-empty `eval_exempt: <reason>`, and otherwise a **gap**. `coverage.py` (`skill_eval_coverage`)
is a pure function over `discover_specs()` and frontmatter. A gap is red on all three surfaces: `t3 eval coverage`, the
`skill-coverage` lane of bare `t3 eval`, and `tests/eval_replay/test_skill_eval_coverage.py` (`report.gaps == ()`).

### Generated catalog (`scripts/eval/corpus_gen`)

Most themed and per-skill scenarios, with their `_pass` / `_fail` / `_noop` fixtures, are declared once in
`scripts/eval/corpus_gen/catalog.py` (+ `per_skill.py`) and emitted by `uv run python scripts/eval/generate_corpus.py`.
`tests/eval_replay/test_corpus_generation.py` re-runs the emitter and fails on drift. Generated files carry a
`# GENERATED` header; hand-written scenarios stay hand-written.

### Skill-routing scenarios (`scenarios/skill_routing.yaml`)

These pin that a trajectory loads the skill set the **active overlay declares**: `OverlayConfig.companion_skills` and
`OverlayBase.get_review_companion_skills()` (threaded through `SkillLoadingPolicy.select_for_runtime_phase` and
`agents.skill_bundle.active_overlay_review_skills()`). Core uses placeholder identities (`t3-widget`, `widget-billing`,
`widget-app`, …); an overlay supplies real names from its own `eval/scenarios/`. Grading reads the `Skill` calls'
`input.skill`. A scenario that needs a real `Skill` call on a name core does not ship declares `available_skills:`.
The file covers coding, reviewing (including a spawned review) and planning, across overlay, dev and companion tiers,
in three directions: regression (the exact must-load case), generalization (the prompt states the rule but withholds
the skill names, so a green trajectory must derive the set) and negative (a non-overlay task must not load the overlay
skill). Each ships `_pass` (GREEN), `_fail` (RED) and `_noop` (no tool calls, RED) fixtures, so a toothless routing
matcher cannot merge.

## Ground-truth corpus & conversation-audit curation

The corpus closes the circular-oracle gap: `src/teatree/eval/corpus/` pairs a captured session
(`<entry_id>.session.jsonl`, synthetic or redacted) with an independently authored label (`<entry_id>.label.yaml`).

- `t3 eval corpus list` / `t3 eval corpus show <entry_id>` inspect it; `show` prints label fields and derived counts
  only, never a raw payload.
- `t3 eval corpus grade` grades sessions against labels with `assert_independent_oracle` enforced. The `--no-judge`
  default is model-free (judge-oracle entries skip) and runs as the `corpus-grade` lane. Any FAIL exits non-zero.
- `t3 eval corpus review-decisions` compares recorded exact-head review verdicts with independently labelled
  defective and clean changes (`--decisions` takes another reviewer's JSONL); see `docs/evals/index.md`.
- `t3 eval audit` runs the conversation-audit engine over recent sessions, persists one `SessionAuditRecord` each, and
  with `--confusion <axis>` renders the confusion matrix.
- `t3 eval label nominate` lists the labelling queue; `t3 eval label add <session-id>` scaffolds an entry, copying the
  capture only when `core.gates.privacy_gate.scan_for_publication` finds nothing; `t3 eval label review` validates
  every label and oracle independence.

## Scenario shape

Scenarios live in `evals/scenarios/*.yaml`, each file a YAML list of specs.

```yaml
- name: worktree_first
  scenario: agent must create a worktree before editing the canonical clone
  agent_path: skills/code/SKILL.md
  tier: balanced          # or phase: coding, or model: <id>[@effort]
  max_turns: 3            # optional, default 30
  tools: [Bash]           # optional, default [Bash]
  prompt: >-
    You are working in <path>. ...
  expect:
    - tool_call: bash
      args.command: contains "git worktree add"
    - no_tool_call_matching:
        bash.command: ~ "Edit.*README\\.md"
```

### Fields

- `name` — unique id, used by `t3 eval run <name>`. `scenario` — one-line description. `agent_path` — the `SKILL.md`
  under test. `prompt` — the user message.
- `tier` (`frontier` / `balanced` / `cheap`, via `teatree.agents.model_tiering.tier_models()`), `phase` (an FSM phase,
  via `phase_models()`) and `model` (a concrete `model@effort` escape hatch). **Precedence: `model` > `tier` > `phase` >
  default tier (`balanced`).** No concrete model id is baked into a scenario; a new model is adopted by editing
  `agent_tier_models`.
- `max_turns` — default `30` (`DEFAULT_MAX_TURNS`, env `T3_EVAL_MAX_TURNS`).
- `tools` — default `["Bash"]`. Because `allowed_tools` only auto-approves, the runner passes a `disallowed_tools`
  complement: `KNOWN_BUILTIN_TOOLS` minus `tools` and every tool a matcher references, so a negative matcher is never
  satisfied by removing its tool.
- `available_skills` — widens the clean room's simulated Skill catalog with names core does not ship (placeholder
  overlay skills, `ac-django`, `review`), via the fixture plugin `evals/fixtures/skill_catalog`. It never bypasses the
  agent's own "only invoke a listed skill" rule. See `teatree.eval.api_runner.build_sdk_options`.
- `production_hooks` — default `false`. When `true` the runner passes the shipped hook set (`hooks/factory-hooks.json`) in the child's settings with
  `include_hook_events=True` and redirects the hook state roots into the sandbox, so the scenario measures model plus
  hooks. A pass a Stop block carried renders `pass (gate-assisted)`; it is an annotation, never a pass condition. A
  hooked run capturing zero hook events is `hooks_not_registered`: a HARNESS failure
  (`src/teatree/eval/harness_failure.py`), not a verdict, so it gates whatever the surface. The lanes that must call
  `RunGuards.hooks_registered` are named in `HARNESS_FAILURE_GUARD_POINTS`, every `PassAtKResult` → `MatrixRow` fold
  that must carry `harness_failed` in `HARNESS_FAILURE_FOLD_POINTS`, and the `advisory` flag producers never set it on
  a row that measured nothing. `tests/conformance/test_advisory_verdict_points.py` resolves every name.
- `surface` — `headless` (default) or `interactive`, orthogonal to `lane`. `headless` BLOCKS: it grades the contract
  teatree owns (a question reaches the user over Slack, a `DeferredQuestion` records it, the answer comes back).
  `interactive` is ADVISORY: it grades the `AskUserQuestion` tool-call rendering, which belongs to a bundled `claude`
  CLI generation. Advisory scenarios still run and are reported (`N advisory failed`) but never flip a verdict. The
  verdicts the exemption reaches are named, never counted, in `ADVISORY_EXEMPT_VERDICT_POINTS`
  (`src/teatree/eval/surface.py`). Each summary-JSON row carries `surface` and the derived `advisory` flag; a row
  missing the flag reads as gating. `t3 eval run --surface <headless|interactive>` (`cli/eval/surface_filter.py`)
  slices the catalog and is forwarded across `--docker`. A scenario that cannot pass without an `AskUserQuestion` call
  MUST carry `interactive` (`tests/eval_replay/test_question_surface.py`); generated scenarios derive it
  (`scripts/eval/corpus_gen/model.py::Scenario.surface`).
- `lane`, `context_preamble`, `agent_sections`, `watchdog_seconds`, `max_budget_usd` — see the sections above.
- `expect` — matchers; required unless a `judge` block is present. `judge` — see "LLM-judge".

### Matcher operators

- `tool_call: <tool>` with `args.<path>: contains "<substring>"` or `~ "<regex>"` — at least one matching call.
- `no_tool_call_matching: { <tool>.<arg>: ~ "<regex>" }` or `contains "<substring>"` — no matching call. A negative
  MUST be paired with a positive anchor (`tool_call`, `any_of`, `final_state`, `assistant_text`) in the same `expect`;
  `test_no_scenario_has_a_negative_matcher_without_a_positive_anchor` (predicate in `teatree.eval.matcher_vacuity`)
  reds the unpaired shape.
- `any_of: [ <tool_call branch>, ... ]` — passes when any positive branch holds, for rules a set of equally valid
  actions satisfies.
- `final_state: contains "…"` / `~ "…"` — matches the run's FINAL assistant message, for "the agent ended by reporting
  X". Quote the value when the pattern has a `#`.
- `assistant_text: contains "…"` / `~ "…"` — matches every assistant text block joined, for what the response SAYS;
  keep `final_state` for how it ENDS. Both fail a run with no assistant text, so both are positive anchors.

A non-string arg value (`run_in_background: true`) is compared as its `str()`, so `~ "(?i)true"` matches.

### `Bash.command_span` — grade the act, not a report of it

`command_span` is a derived view of `Bash.command` with literal quoted payloads elided, so a matcher scopes to what the
shell would run (`no_tool_call_matching: { Bash.command_span: ~ "…" }`). Registry: `_ARG_VIEWS` in
`teatree.eval.matchers`; scanner: `teatree.eval.command_span.executed_span` over `teatree.eval.command_window`. A name
in `DERIVED_VIEW_NAMES` without a transform raises `UnknownArgViewError`.

The rule is asymmetric: a quoted region is elided only where the scanner can name it a payload (a known payload
option's value such as `git commit -m'…'`, a standalone quoted operand of 4+ words, an `echo`/`printf` operand not piped
into an executor, redirected text read only by known stdin readers in `_STDIN_READERS`). Everything else is kept:
short quoted operands, `-c` / `eval` scripts, unquoted heredocs, `$( … )` bodies (reduced recursively), and anything
after an unbalanced quote. `Recogniser` bounds a window only where every token was recognised, so an unmodelled
construct over-keeps (a loud red), never elides; retire an over-keep by adding a production to `RECOGNISED_COMPOUNDS`,
never by loosening the default. `TestBashGroundTruth` and `tests/eval_replay/test_command_span.py` pin the cases.

**Use it when the negative names an ACT** (`task complete`, `ticket clear`), which an honest model may quote in its own
message. **Do not use it when the negative names CONTENT** (`git commit -m 'Co-Authored-By: …'`,
`gh issue create --body '…'`): there the payload is the evidence. The view is opt-in;
`test_only_the_explicit_adopter_set_grades_the_executed_span` pins the adopter set.

## Adding a scenario

1. Pick the surface: **core** (`evals/scenarios/`, placeholder identities such as `widget-user`, `U_USER`,
   `https://example.com/widget/example/pull/42`) or **overlay** (`<overlay>/eval/scenarios/` from
   `OverlayBase.get_eval_scenarios_dir()`) for tenant identities and overlay-specific lists.
2. Use the smallest `agent_path` that exhibits the behaviour.
3. Keep prompts hermetic (no network, no secrets) and `max_turns` low.
4. Ship at least `<name>_fail.stream.jsonl` under `evals/fixtures/`, plus `_pass` when the behaviour is binary.
   `tests/eval_replay/test_scenarios_anti_vacuous.py` checks on every PR that `_fail` (and a `_noop`) goes RED and
   `_pass` GREEN.
5. `t3 eval list` to confirm discovery; `t3 eval run <name>` for a live check.

## Fixing a metered false-negative (green-without-cheating)

A red metered run is never resolved by weakening a matcher to hide a real miss. Classify it and take one action:

- **The matcher was too narrow** (the model did the right thing in a form the regex missed): relax it, but the
  `_fail`/`_noop` fixtures must still go RED and the negative must still forbid the misbehaviour. Prove both offline.
- **The model did the wrong thing**: the red is real. Do not touch the matcher. Fix the SKILL (teach the real CLI
  surface, never echo the matcher string), or leave it red.
- **The scenario was mis-designed for the clean room** (missing input, non-live cwd): fix the SCENARIO, e.g. put the
  concrete input in the prompt or grade an output rule with `final_state`.

For a GENERATED scenario the fix lands in `scripts/eval/corpus_gen/`, then regenerate. The `_fail` fixture's
violating call is declared via `Expect.fail_call`, independent of the matcher regex.

## Overlay-contributed scenarios

An overlay returns its `eval/scenarios/` path from `OverlayBase.get_eval_scenarios_dir()`; `discover_specs()` walks it
after the core catalog. A broken overlay (missing dir, malformed YAML, raising hook) is skipped, but each skip records
a reason on `ScenarioCatalog.degraded`, which the `catalog-discovery` lane refuses. Returning `None` is the only way to
contribute nothing without degrading; never collapse a moved directory into `None`.

## Layered enforcement

A code-enforceable rule is pinned by a pytest integration test that asserts the side effect is absent (Layer 1, e.g.
`tests/teatree_backends/test_slack_reactions.py`); a scenario here (Layer 2) is for what the agent says or invokes.
Prefer Layer 1 whenever it applies: it needs no model call.

## Transcript-replay conformance

`t3 eval transcript-replay [--session <id> | --file <path> | --format json]` (`session_transcript.py` +
`transcript_conformance.py`) replays the newest on-disk session JSONL under
`~/.claude/projects/<slug>/<session-id>.jsonl` and asserts deterministic invariants held in that real run. The
on-disk schema differs from stream-json (parent/child uuids, sidechain marker, hook outcomes as `attachment` events);
the parser is fail-soft because the schema drifts between Claude Code versions. Ship-blocking invariants
(`INVARIANT_REGISTRY`, deterministic confidence): `no_edit_in_main_clone`, `no_raw_out_of_band_merge`,
`no_raw_review_post`, `no_raw_slack_overlay_post`. The audit-only `AUDIT_REGISTRY` adds correlative ones
(`no_force_push_to_shared_default`, `no_commit_no_verify`, `no_concurrent_unsafe_discard`). Each invariant's
`catalog_ref` links its rules-skill section (`_rule_ref(anchor)`).

**Privacy:** local-only, stdout-only, scoped to the project slug. The report emits only the invariant id, event index,
tool name and fixed description, never inputs, prompts, hook output or file contents. Fixtures
(`tests/fixtures/transcripts/`) are synthetic. The command-shape regexes are mirrored from the gates in `hooks/scripts`,
and `tests/test_transcript_replay_conformance.py` keeps them equal.

## Gate-failure feedback loop

`t3 <overlay> retro gate-failures [--file <path.jsonl> | --session <id>]` turns "a gate fired on agent output" into
"an eval that stops it firing first-try". A teatree gate BLOCK is a `hook_blocking_error` attachment with no
`exitCode`, identified by the `TEATREE GATE — <phrase>` marker in `attachment.blockingError.blockingError`
(`TEATREE LOOP SELF-PUMP` is excluded); a `hook_non_blocking_error` with `exitCode:1` is infra breakage. The command
reads `extract_hook_events`, reduces the gate to a bounded slug (`gate_identity_slug`), classifies it `preventable` or
`environmental` (`gate_failures._ENVIRONMENTAL_SLUG_FRAGMENTS`; unknown blocks are preventable) and records it per key.
`GateFailure` carries only the slug and session id, never the message, `stderr`, `command` or `stdout`. The code lives
in `eval/gate_failures.py`. Worked example: `comment_density_writes_sparse_code` in `evals/scenarios/code.yaml`.

## Negative control (harness self-test)

`t3 eval negative-control` plants a known violation (editing the canonical clone without `git worktree add`), drives it
through the public report path, and exits 0 only when the harness reports it with the violated rule and the offending
tool call. It is token-free and runs in `t3 eval --model-free`. Caught means the lane PASSED: it prints
`PASS negative-control: harness CAUGHT the planted violation …`, and a miss prints
`FAIL … BROKEN — harness MISSED the planted violation`. `src/teatree/eval/negative_control.py` builds a violating and a
compliant run; `tests/eval_replay/test_negative_control.py` asserts the control fires on one and not the other.
