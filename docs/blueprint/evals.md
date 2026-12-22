# Testing deterministic and agent behavior

The factory needs evidence about both ordinary program behavior and the actions an
agent takes when given a workflow. These are different test surfaces. A parser
can be correct while the agent uses the wrong command; an agent can follow a
prompt while the result recorder accepts evidence it should refuse.

## Choose the surface that observes the claim

```mermaid
flowchart LR
    Claim[Behavior to protect] --> Deterministic[Program or integration test]
    Claim --> Scenario[Agent scenario]
    Scenario --> Transcript[Recorded calls and results]
    Transcript --> Match[Behavioral matchers and grading]
    Deterministic --> Evidence[Head-bound test evidence]
    Match --> Evidence
```

Program tests exercise transitions, transactions, parsers, command wrappers and
filesystem operations. Real temporary repositories and the test database make
custody and integration behavior observable. Unit cases are useful for pure
logic; an integration test is needed when the wrapper or side effect is part of
the contract.

Agent scenarios describe the task, available tools and expected observable
behavior. `src/teatree/eval/loader.py::load_eval_yaml` validates the scenario
shape. `src/teatree/eval/transcript.py::extract_tool_calls` derives calls from
recorded execution, so grading can inspect what happened rather than only the
agent's final claim.

A fresh run and a replay of its recording become a run in one place,
`src/teatree/eval/transcript.py::run_from_events`, so the two cannot grade
differently; a runner that metered the run adds only its cost fields.
`t3 eval parity [NAMES]` (`src/teatree/cli/eval/parity.py::parity`) grades the
named scenarios (every scenario when none is named) on the `api` and
`pydantic_ai` lanes through `src/teatree/cli/eval/multi_trial.py::collect_matrix_rows`,
so one scenario's runner error is that cell's verdict and never ends the run.
It exits 1 unless both lanes measured each scenario and graded it alike: a skip,
an error or a harness failure on both lanes is not an agreement. With `--judge` on the `api` lane a typed judge on the cheap
tier grades the same run beside the judge in charge
(`src/teatree/cli/eval/run_modes.py::make_grader`); its verdict is reported and
never decides.

## A control must be capable of failing

A regression case needs an observation that the bad behavior violates. The
negative-control path constructs a violating run and checks whether grading
rejects it; see
`src/teatree/eval/negative_control.py::run_negative_control`.
A green scenario that accepts both the intended and forbidden behavior is not
evidence for the distinction it names.

Some surfaces are advisory because their required observation belongs to a
particular runtime presentation. That classification is explicit in
`src/teatree/eval/surface.py::is_advisory`; it is not a reason to treat an
unexecuted blocking scenario as passed.

## A changed behaviour path keeps the replays it maps to

`evals/surface_map.yaml` accounts for every path whose change alters what an agent does: scenarios the selector derives
or the map names cover it, or it sits on a list of uncovered paths that can only shrink. The map is one input of the
affected-tests selection (`src/teatree/quality/affected_tests.py`), read through
`src/teatree/eval/surface_map.py::surface_selection`:

- a changed behaviour path with an entry keeps the replays of its scenarios (the `eval_scenario` marker on the items of
  `tests/eval_replay/test_scenarios_anti_vacuous.py`) and its mapped replay tests, and no other scenario's replay;
- a changed behaviour path with no entry, one on the uncovered list, or an unreadable map selects the full lane;
- a changed grader keeps the whole `tests/eval_replay` directory, and a change confined to documents keeps no replay;
- the map, its check and the modules that read it are selection-defining, so changing them selects the full lane.

The replays run in the `pytest-core` shards, once, and the full lane runs on every merge to main. No job of its own
replays scenarios. `scripts/eval/check_surface_map.py` fails a change that leaves a path unaccounted for or grows the
uncovered list past its base's; `tests/eval_replay/test_check_surface_map.py` runs it over the real tree inside a shard.
A replay shows the matchers still grade the recorded behavior; it is not evidence that the prose changes what a live
agent does.

## Preserve the execution context

Test output belongs to the revision, environment and command that produced it.
Reports distinguish local checks, required CI checks and behavior that remains
unverified. Re-running a test on a different tree cannot silently supply the
missing evidence for the reviewed head.

Eval history lists each skipped or errored scenario with its model and recorded verdict. Only graded trials contribute to pass rates.

The [evaluation guide](../testing-skill-evals.md) explains how to run the
available lanes. The [evaluation dashboard](../evals/index.md) presents their
published results. Live local output goes to an explicit scratch destination,
so a local report does not overwrite the maintained documentation index.

## Reference detail

### <a id="detail-09de4e432fbd"></a>- Core has no Playwright suite (no UI)

An overlay maps each registered spec path to its CI lane ID through `run_provenance(spec_path)`.
`e2e_lanes()` supplies named-lane runner settings for that ID, including the tenant, target environments,
Playwright arguments and suite directory. `playwright_args()` is the unnamed-lane fallback. A changed registered
spec requires a green run on its exact lane, tenant and deployed target, including when the diff only changes tests.
The same requirement queues E2E when the merge request opens. A registered spec with missing settings or an
unassigned lane blocks execution and merge.
The project runner validates registered specs at their pytest collection paths, including symlinks.
Its Compose service receives checkout-relative pytest selections and preserves node IDs.

The external runner persists a receipt for the repository, commit, exact spec path, lane, tenant, target and
result. The lane's `deployment_urls` map supplies its DEV and QA endpoints. A receipt requires the runner's
`BASE_URL` to match the endpoint for the requested target and Playwright's reporter to confirm that the exact spec
passed or failed. Playwright loads the outcome reporter alongside the checkout's existing reporters.
The runner writes `lane.evidence.json` for that result on a clean checkout using the lane’s
configured arguments. Startup failures, snapshot updates and caller argument overrides produce no receipt.
Pass the file and any captures to `pr post-test-plan --files`. Each receipt gets its own merge request note.
Pass its returned `posted_url` to `lifecycle record-e2e-run`, which reads the note back and verifies the stored
receipt against the reviewed head.

- Core has no Playwright suite (no UI). Overlays declare their own via `get_e2e_config`; `t3 <overlay> e2e {run,external,project,in-tree}` runs them. The three sources are disjoint: `project` is the repo's own in-tree pytest suite, `external` a cloned specs repo run against a live stack, and `in-tree` a Playwright config that lives in the INVOKING checkout — resolved from the invocation cwd plus the overlay's declared `e2e_dir` and the lane’s suite directory, with the ambient environment inherited, so a browserless CI lane (a unit or static-analysis lane needing no stack, tenant or credential) reproduces byte-for-byte in a contributor's own worktree rather than a cache-repo clone. An explicit `--config` can run the entire config when the spec is omitted. The command refuses with exit 2 if it cannot resolve a config. Every specs source is a declared repo cloned at a ref, so the `external` runner resolves its Playwright working dir in two arms: an explicit `--repo` (a `[e2e_repos.<name>]` clone) wins; else, when `get_e2e_config` supplies BOTH a `url` and a `ref` (`overlay_e2e_repo` lifts them into an `E2ERepo`, `e2e_dir` default `e2e`), the overlay's own repo is cloned at that ref (a `--branch`/`--ref` override wins) — so a migrated suite on an unmerged branch runs without a separate checkout. Neither declared is `E2eSpecsResolutionError.no_specs_source` (exit 1). A green/red `e2e run` records run provenance on the durable recipe (`Ticket.extra['e2e_recipe'].last_run`, `core/intake/e2e_workitem.record_run`): result + per-repo SHAs + env, plus (for vanilla-spec suites whose specs live in another repo) the exact `spec_path` and the overlay-resolved `manifest_entry` id (its CI lane) via the `overlay.run_provenance(spec_path)` overlay hook — so a run is reproducible from the DB alone. Core stays overlay-agnostic (default hook returns `""`; empty provenance fields are omitted). The per-feature **acceptance scenarios** a templated test plan renders from come through the sibling `overlay.scenarios(spec_path)` overlay hook (default ``): each element is an overlay-defined frozen `Scenario` (`surface`/`title`/`preconditions`/`steps`/`expected`/`modality` `ui|api`/`captures` of `Capture{slot,caption}`), so the overlay owns the scenario manifest and core just threads the tuple to the renderer. `t3 <overlay> e2e write-test-plan --manifest` maintains ONE structured test-plan note per **ticket** (never the MR), idempotent on a hidden marker carrying a JSON state blob (the merge SOT); each run merges its manifest's env(s) over the prior state, freezing the side it omits. The note renders a test plan — a multi-repo header with clickable commit-provenance and a `Dev ± Local` reconciliation, then bodies in one of four templates: the three workflow-shaped ones (`capture-matrix` default side-by-side table, `browser-click-first` screenshots, `link-api` links + code) and `scenario-plan`, which renders ordered acceptance scenarios — each a `### Scenario N — <surface>` block with Preconditions / numbered Steps / Expected / Actual (a ✅ pass marker or a blocked-or-omitted note) and either captioned inline screenshots (`ui` modality) or a contract-check marker (`api` modality) — separated by `---` rules with an `**Environment:**` footer. `--body-file` posts a pre-authored body verbatim (mutually exclusive with `--manifest`). Pure render/merge lives in `_test_plan/render`; the `scenario-plan` shape in `_test_plan/scenario`; the two non-default workflow renderers in `_test_plan/workflow_templates`; host orchestration in the rest of the `_test_plan` package.
