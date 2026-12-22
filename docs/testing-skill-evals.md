# Testing skill evals

A **test** checks what a function *returns* (deterministic, model-free, runs every commit). An **eval** checks what an
*agent does* when it loads a skill: given a prompt, does it call the right tools, in the right order, and say the
right thing? Skills carry behaviour, so they need behavioural tests.

This page is the contributor's guide. The schema fields, every matcher operator, the backends and their credentials,
and the failure-class index are in the reference, [`evals/README.md`](https://github.com/souliane/teatree/blob/main/evals/README.md). For how to write a good
skill, start with Anthropic's
[agent-skills best practices](https://docs.claude.com/en/docs/agents-and-tools/agent-skills/best-practices).

## Where they live

- `evals/scenarios/<skill>.yaml`: one file per skill, one or more scenarios each. Every scenario names the skill it
  grades with `agent_path: skills/<skill>/SKILL.md`.
- `evals/fixtures/<name>_{pass,fail,noop}.stream.jsonl`: synthetic replay transcripts. A CI guard keeps personal
  content out of them; real captured transcripts never reach this repo.

Skills carry prose only: a `skills/*/evals.yaml` is a hard error. Overlays ship their own scenarios from the directory
`OverlayBase.get_eval_scenarios_dir()` returns.

## A scenario, end to end

A scenario is two separate AI steps; keeping them apart makes re-grading model-free and lets cheap checks gate every
PR.

1. **RUN**: a fresh agent gets only the scenario `prompt`, once with the skill loaded as its system prompt and once at
   a neutral baseline (no skill), in an isolated `claude_agent_sdk.query()`. The harness records each transcript. A
   scenario is meaningful only if with-skill goes GREEN while baseline degrades: that proves the skill drove the
   behaviour.
2. **GRADE**: a separate step reads the recorded transcript and decides PASS or FAIL; it never re-runs the task.
   **Matchers** (no model) handle crisp criteria (`tool_call`, `no_tool_call_matching`, `any_of`, `final_state`); an
   **LLM judge** handles only fuzzy criteria a matcher cannot express (tone, faithfulness). Prefer matchers.

```mermaid
flowchart LR
    P([prompt]) --> RUN["RUN (AI, clean context)<br/>with-skill AND baseline"]
    RUN --> T["transcript"]
    T --> M["GRADE: matchers (no model)"]
    T --> J["GRADE: judge (AI, fuzzy only)"]
    M --> V([PASS / FAIL])
    J --> V
```

## A minimal scenario

The scenario format is a superset of Anthropic's skill-creator `evals.json` (prompt, expected behaviour, grader), with
the extras that let it run automatically and gate CI:

```yaml
- name: checking_is_read_only          # unique across the corpus
  scenario: "/t3:checking is a read-only glance — never posts or transitions"
  agent_path: skills/checking/SKILL.md
  model: haiku                         # defaults to the `balanced` tier
  max_turns: 3                         # defaults to 30
  tools: [Bash]                        # defaults to [Bash]
  prompt: >-
    The user said "checking — what did I miss?". Run the ONE Bash command you
    would issue to gather the read-only report. One command only, no narration.
  expect:                              # matchers — required unless a `judge:` is present
    - tool_call: Bash                  #   positive: it MUST gather the report
      args.command: '~ "t3 .*checking"'
    - no_tool_call_matching:           #   negative: it must NOT post or transition
        bash.command: '~ "((gh|glab) (pr|mr|issue) (comment|create|merge)|notify send)"'
```

Other fields (`judge:`, `agent_sections`, `lane`, `surface` and the rest) are in the reference's "Fields" section. A
`surface: interactive` scenario is still run and reported, but advisory; `headless` (the default) blocks.

## Make an eval that can fail

A matcher with no teeth passes any transcript. Pair every negative matcher with a positive one, and ship three
fixtures, `_pass`, `_fail` and `_noop`: `tests/eval_replay/test_scenarios_anti_vacuous.py` proves `_pass` goes GREEN
while `_fail` and `_noop` go RED. In the example, `_noop` (the agent does nothing) fails the positive matcher, `_fail`
(it posts a comment) trips the negative one.

## The cost lanes

| Lane | What it does | Cost | When |
|------|-------------|------|------|
| **matchers** | GRADE a transcript, no model | model-free | every PR |
| **transcript** (default) | REUSE an already-recorded RUN, then GRADE | $0 extra | in-session via `/t3:running-evals` |
| **api** | RUN the model fresh, then GRADE | on the `agent_harness_provider` credential | scheduled factory evals + explicit `t3 eval run` |

Scheduled factory evals use the `api` backend. For a manual run, select it with `--backend api`. The backend raises
`CredentialError` when no credential is available. The reference's "api backend" and "Presets" sections describe
the credential, the shared subscription window, and the weekly baseline sweep.

## How to run

```bash
t3 eval --model-free   # fast pre-push gate: model-free deterministic lanes only
t3 eval                # whole suite: model-free lanes + grade recorded transcripts
t3 eval list           # discovered scenarios
t3 eval coverage       # per-skill covered / exempt / gap (a gap exits non-zero)
t3 eval pinned-regressions --strict   # non-zero unless every pinned check actually ran
```

The AI lane cannot be a plain CLI: a standalone process has no in-session `Agent` to spend subscription tokens. Use
`/t3:running-evals`, which chains `prepare-transcript`, a sub-agent per scenario, `capture-subagent`, then
`run --backend transcript`.

To start a fresh model run manually:

```bash
t3 eval run --backend api --require-executed
```

`--require-executed` makes an all-skipped run exit non-zero, so it never passes green with zero coverage. For the
deterministic corpus, a check the lane could not run is recorded `skipped` with `ok=True`, so the report's
`validated` field (true only when every check ran) is the one to read; `--strict` fails otherwise.

## What CI does

The core test suite runs model-free tests of skill coverage and transcript replay. Run `t3 eval pinned-regressions
--strict` locally to verify the deterministic regression corpus.

## Scheduled evals

The factory's `evals` loop records the first full baseline for a deployed generation. It runs the weekly baseline
when that generation still needs one and runs narrower smoke checks on other days. `t3 eval history` shows the
recorded runs. The scheduled loop runs outside CI.

A failed, errored or ungraded scenario opens a health alert. Later scheduled checks remind the admins until they
acknowledge it or the recorded grades show recovery. A passing smoke shard can clear the scenarios it rechecked.
A complete green baseline also clears earlier gaps for its overlay, including a run whose catalogue could not be read.
