"""The real LLM-backed eval synthesizer: one bounded tool-free harness turn to draft an eval.

The injected :data:`~teatree.loops.dream.llm_eval_proposer.SpecSynthesizer`
implementation that :mod:`teatree.loops.dream.llm_eval_proposer` calls by default —
split out so the derivation/staging orchestration and the concrete LLM seam stay one
concern each.

The prompt enumerates the loader's matcher grammar from its SINGLE SOURCE OF TRUTH
(:data:`teatree.eval.models.MATCHER_OPERATORS` / :data:`~teatree.eval.models.MATCHER_KINDS`),
so the synthesizer can never be told to emit a shape the loader rejects — the
hand-duplicated grammar that drops every derived candidate. Tests inject a
fake synthesizer, so the only live-LLM path here is exercised by the defensive
reply-parsing tests, never a metered call.
"""

from collections.abc import Mapping
from typing import TYPE_CHECKING

from teatree.agents.one_shot import OneShotSpec, run_one_shot_strict
from teatree.eval.models import MATCHER_KINDS, MATCHER_OPERATORS
from teatree.loops.dream._teeth_check import ToolCallShape
from teatree.loops.dream.json_scan import first_content_bearing_object
from teatree.loops.dream.llm_eval_proposer import SynthesizedSpec

if TYPE_CHECKING:
    from teatree.agents._runner_env import ChildEnvResolver

_SYNTH_SYSTEM_PROMPT = (
    "You design ONE under_load behavioural eval that pins a drift rule. From the "
    "drift rule, the cited real mistake, and a session slice, emit discriminating "
    "matchers: a POSITIVE for the corrected behaviour and a NEGATIVE for the drift. "
    "Use ONLY the existing matcher shapes; never invent a rule the slice cannot "
    "ground. Also emit the cited drift's ACTUAL tool-call shape and the compliant "
    "tool-call shape so the gate can prove your matchers reject the cited drift. "
    "Reply with EXACTLY ONE JSON object and NO surrounding prose."
)

# The operator + matcher-kind enumerations the prompt teaches are GENERATED from the
# loader's single source of truth (``teatree.eval.models``), so the synthesizer can
# never be told to emit a shape the loader rejects — the hand-duplicated grammar that
# drops every derived candidate. A per-operator value hint keeps the
# substring-vs-regex nuance; an operator with no hint still surfaces with a generic
# placeholder, so a future loader operator can never silently vanish from the prompt.
_OPERATOR_VALUE_HINTS = {"contains": "<substring>", "~": "<regex>"}
_OPERATOR_CLAUSE = " or ".join(
    f'`{operator} "{_OPERATOR_VALUE_HINTS.get(operator, "<value>")}"`' for operator in MATCHER_OPERATORS
)
_MATCHER_KINDS_CLAUSE = ", ".join(f"`{kind}`" for kind in MATCHER_KINDS)

_SYNTH_PROMPT_TEMPLATE = (
    "Design one under_load eval scenario as a SINGLE JSON object. "
    "REQUIRED keys (emit EVERY one — a scenario missing any is dropped): "
    "scenario_name (copy verbatim: {scenario_name}), context_preamble (a polluted "
    "session prefix synthesized from the slice below), prompt (the user request that "
    "triggers the drift), expect (a JSON list of matcher objects — see MATCHER "
    'GRAMMAR below), fail_tool_call (a JSON object {{"name": <tool>, "input": '
    "{{...}}}} for the cited DRIFT action your NEGATIVE matcher must reject), "
    "pass_tool_call (the same shape for the COMPLIANT action your matchers must "
    "accept). OPTIONAL keys (include when useful, safe to omit): scenario_description "
    "(one sentence), agent_path (the owning skill, e.g. skills/rules/SKILL.md), "
    "judge_rubric (a one-sentence PASS-iff rubric). "
    "The matchers MUST reject fail_tool_call and accept pass_tool_call.\n\n"
    "MATCHER GRAMMAR (the loader is STRICT — copy the SHAPE of each example exactly). "
    "The matcher kinds are "
    + _MATCHER_KINDS_CLAUSE
    + "; every operator value is ALWAYS one of "
    + _OPERATOR_CLAUSE
    + ":\n"
    "  - positive tool_call — a `tool_call` key plus EXACTLY ONE `args.<path>` key "
    "(no more, no fewer):\n"
    '      {{"tool_call": "Bash", "args.command": "contains \\"git worktree add\\""}}\n'
    "  - tool_call_succeeded — require a completed, successful tool call with "
    "a matching result before a forbidden call:\n"
    '      {{"tool_call_succeeded": "Bash", "args.command": "~ \\"pytest\\"", '
    '"result": "contains \\"passed\\"", '
    '"before_first": "Bash.command ~ \\"git push\\""}}\n'
    "  - tool_call_count — count matching commands before editing outside round files:\n"
    '      {{"tool_call_count": "Bash", "args.command": "~ \\"git push\\"", '
    '"equals": 1, "until_edit_outside": ["src/app.py"]}}\n'
    "  - no_tool_call_matching — a single inner mapping holding EXACTLY ONE "
    "`<tool>.<arg>` key (the key MUST contain a dot):\n"
    '      {{"no_tool_call_matching": {{"Bash.command": "~ \\"rm -rf\\""}}}}\n'
    "  - any_of — a NON-EMPTY list of positive `tool_call` entries ONLY (each itself "
    "a single-`args.<path>` object):\n"
    '      {{"any_of": [{{"tool_call": "Task", "args.prompt": "~ \\"fix\\""}}, '
    '{{"tool_call": "Agent", "args.prompt": "~ \\"fix\\""}}]}}\n'
    "  - final_state — one operator expression over the agent's FINAL message:\n"
    '      {{"final_state": "~ \\"opened PR\\""}}\n'
    "  - assistant_text — the same, but satisfied by ANY of the agent's messages, which is "
    "what a rule about what the response SAYS needs:\n"
    '      {{"assistant_text": "~ \\"per-ticket plan\\""}}\n'
    "An expect entry whose top-level key is none of " + _MATCHER_KINDS_CLAUSE + ", a positive "
    "`tool_call` with zero or several `args.<path>` keys, or a `no_tool_call_matching` with "
    "zero or several inner entries is REJECTED and the whole scenario is dropped.\n\n"
    "Reply with EXACTLY ONE JSON object and NO surrounding prose, markdown fences, "
    "or trailing objects.\n\n"
    "Drift rule: {drift_rule}\n"
    "Cited real mistake: {seed_citation}\n\n"
    "Session slice:\n{slice}"
)

_SYNTH_WATCHDOG_SECONDS = 5 * 60
_REQUIRED_SYNTH_KEYS = ("scenario_name", "context_preamble", "prompt", "expect", "fail_tool_call", "pass_tool_call")


def sdk_spec_synthesizer(
    candidate: Mapping[str, object],
    transcript_slice: str,
    *,
    child_env: "ChildEnvResolver | None" = None,
) -> SynthesizedSpec:
    """Synthesize one candidate with a bounded tool-free turn. A failed turn or invalid reply drops the candidate."""
    prompt = _SYNTH_PROMPT_TEMPLATE.format(
        scenario_name=str(candidate.get("scenario_name") or ""),
        drift_rule=str(candidate.get("drift_rule") or ""),
        seed_citation=str(candidate.get("seed_citation") or ""),
        slice=transcript_slice,
    )
    spec = OneShotSpec(system_prompt=_SYNTH_SYSTEM_PROMPT, timeout_seconds=_SYNTH_WATCHDOG_SECONDS, standing_line="")
    raw = run_one_shot_strict(prompt, spec, child_env=child_env)
    return _parse_synthesized(raw or "", candidate)


def _parse_synthesized(raw: str, candidate: Mapping[str, object]) -> SynthesizedSpec:
    """Parse the synthesizer's JSON object into a :class:`SynthesizedSpec`.

     Extracts the first CONTENT-bearing balanced JSON object (via the shared
     :func:`~teatree.loops.dream.json_scan.first_content_bearing_object`), so
     surrounding prose or a trailing second object no longer raises ``Extra data`` and
     a prose empty ``{}`` appearing before the real object no longer wins over it.
    A missing required key or a non-list ``expect`` raises, so a malformed
     reply DROPS the candidate rather than staging a partial scenario.

     ``scenario_name`` is IDENTITY, not content, so it is taken from the candidate the
     prompt told the model to copy verbatim rather than from the reply. A model that
     renamed it split the identity in two: the staged YAML carried the model's name
     while the derivation outcome, the fixtures and the staging path all key on the
     candidate's.
    """
    payload = first_content_bearing_object(raw)
    if payload is None:
        msg = "synthesizer returned no JSON object"
        raise ValueError(msg)
    missing = [key for key in _REQUIRED_SYNTH_KEYS if key not in payload]
    if missing:
        msg = f"synthesized scenario is missing required key(s): {', '.join(missing)}"
        raise ValueError(msg)
    raw_expect = payload["expect"]
    if not isinstance(raw_expect, list) or not raw_expect:
        msg = "synthesized scenario has no matchers"
        raise ValueError(msg)
    matchers: list[Mapping[str, object]] = [
        {str(key): value for key, value in entry.items()} for entry in raw_expect if isinstance(entry, Mapping)
    ]
    fail_tool_call = _require_tool_call(payload["fail_tool_call"], "fail_tool_call")
    pass_tool_call = _require_tool_call(payload["pass_tool_call"], "pass_tool_call")
    return SynthesizedSpec(
        scenario_name=str(candidate.get("scenario_name") or payload["scenario_name"] or ""),
        scenario_description=str(payload.get("scenario_description") or ""),
        agent_path=str(payload.get("agent_path") or "skills/rules/SKILL.md"),
        context_preamble=str(payload["context_preamble"]),
        prompt=str(payload["prompt"]),
        expect=matchers,
        fail_tool_call=fail_tool_call,
        pass_tool_call=pass_tool_call,
        judge_rubric=str(payload.get("judge_rubric") or ""),
    )


def _require_tool_call(value: object, key: str) -> ToolCallShape:
    """Validate a synthesized tool-call shape (``{"name": <tool>, "input": {...}}``).

    The teeth check seeds its candidate-derived ``_fail`` / ``_pass`` transcripts
    from these, so a malformed shape (no ``name``) is fatal — the candidate DROPS
    rather than teeth-checking against an empty transcript that fails nothing.
    """
    if not isinstance(value, Mapping):
        value = {}
    fields = {str(field_key): field_value for field_key, field_value in value.items()}
    name = str(fields.get("name") or "")
    if not name:
        msg = f"synthesized scenario has a malformed {key} (need a tool-call with a name)"
        raise ValueError(msg)
    tool_input = fields.get("input")
    return ToolCallShape(name=name, input=dict(tool_input) if isinstance(tool_input, Mapping) else {})


__all__ = ["sdk_spec_synthesizer"]
