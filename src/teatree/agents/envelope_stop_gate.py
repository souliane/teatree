"""Refuse a headless turn-end that carries no usable result envelope.

The instruction is the primary control (:mod:`teatree.agents.envelope_contract`
teaches the contract, and the one-shot lifetime beside it); this is the net under
it. Without the net, a run that ends without the envelope is discovered only by
the recorder — after the turn is over, the context is gone, and the whole run has
to be re-dispatched from scratch. Refusing at ``Stop`` turns that wasted run into
one extra turn, in the same context, with the work still in hand.

It is *satisfiable*, never a filter: the refusal tells the agent what to write,
and the agent writing the real envelope is the only thing that clears it. Nothing
here relaxes the contract or manufactures a result — the recorder's verdict is
unchanged whether this gate fired or not, and the gate reuses the recorder's own
:func:`~teatree.agents.runner_result.parse_result` +
:func:`~teatree.agents.result_schema.check_evidence` so the two can never disagree
about what counts as an envelope.

**Bounded, and it fails OPEN.** It refuses at most
:data:`ENVELOPE_STOP_REFUSALS` times per run, never re-refuses a turn a
Stop hook already blocked (``stop_hook_active``), and returns "allow" on any
unreadable transcript or unexpected error. A gate that can wedge a dispatch is
worse than the failure it guards, so every uncertain path here lets the turn end.
"""

import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

from claude_agent_sdk.types import HookCallback, HookContext, HookJSONOutput, HookMatcher, StopHookInput

from teatree.agents.envelope_contract import required_keys_phrase
from teatree.agents.envelope_refusal import is_owner_stop_refusal
from teatree.agents.result_schema import AgentResultBlob, ProseSummaryPolicy, check_evidence
from teatree.agents.result_schema_owner_stop import owner_stop_error, owner_stop_refusal_reason
from teatree.agents.runner_result import ResultEnvelopeError, parse_result
from teatree.core.modelkit.owner_stop_misfits import owner_stop_misfit
from teatree.core.modelkit.phases import normalize_phase

logger = logging.getLogger(__name__)

#: How many turn-ends one run may have refused before the gate stands down. Two
#: is one correction plus one retry of it: past that the agent is not going to
#: produce the envelope, and holding the run open only burns tokens — the
#: recorder's refusal and the bounded corrective re-dispatch take over.
ENVELOPE_STOP_REFUSALS = 2

#: How many times one run is sent back to rewrite an owner message the card checks refused, then the recorder decides.
OWNER_STOP_REWRITES = 2
#: How many times one run is sent back to correct a result its recorder would refuse, then the recorder decides.
OUTPUT_REPAIRS = 1
#: How many times one run is asked to look again at an answer that nothing in it supports, then the answer stands.
SECOND_LOOKS = 1
#: Phases whose run writes to the owner: a refused message there is the owner's silence, so the session rewrites it. A
#: shipping run that cannot open its pull request has nothing else to hand over than its question.
_OWNER_FACING_PHASES = frozenset({"coordinating", "shipping"})


class EnvelopeStopGate:
    """Refuses a run's turn-end while its output carries no usable envelope.

    One instance per agent dispatch — the refusal count is that run's, and a
    fresh dispatch starts from zero. A *limit* of ``0`` (or below) disables the
    gate, matching the ``0 = disabled`` convention of the spawn ceiling and the
    watchdog ceilings.
    """

    def __init__(
        self,
        phase: str,
        *,
        limit: int = ENVELOPE_STOP_REFUSALS,
        output_check: Callable[[AgentResultBlob], str] | None = None,
        second_look: Callable[[AgentResultBlob], str] | None = None,
    ) -> None:
        self.phase = phase
        self.limit = limit
        self.output_check = output_check
        self.second_look = second_look
        self.looks = 0
        self.refused = 0
        self.rewrites = 0
        self.repairs = 0

    @property
    def enabled(self) -> bool:
        """Whether *phase* owes an envelope at all.

        ``scoping`` and ``retro`` may legitimately end on prose
        (:meth:`~teatree.agents.result_schema.ProseSummaryPolicy.accepted`), so
        blocking their turn-end would refuse a run the recorder accepts.
        """
        return self.limit > 0 and not ProseSummaryPolicy.accepted(self.phase)

    async def stop(
        self,
        input_data: StopHookInput,
        tool_use_id: str | None,
        context: HookContext,
    ) -> HookJSONOutput:
        """Allow or refuse one turn-end; any failure to decide allows it."""
        del tool_use_id, context
        try:
            return self._verdict(input_data)
        except Exception:
            logger.exception("envelope stop gate failed; allowing the turn to end")
            return {}

    def _verdict(self, input_data: StopHookInput) -> HookJSONOutput:
        if not self.enabled:
            return {}
        agent_text = _assistant_text(input_data.get("transcript_path", ""))
        if not agent_text:
            return {}
        missing = _missing_envelope_reason(agent_text, self.phase)
        if (correction := self._correction_request(agent_text, missing)) is not None:
            return correction
        if input_data.get("stop_hook_active") or self.refused >= self.limit or missing is None:
            return {}
        self.refused += 1
        return self._refusal(missing)

    def _correction_request(self, agent_text: str, missing: str | None) -> HookJSONOutput | None:
        if self.rewrites < OWNER_STOP_REWRITES and (refusal := _owner_stop_refusal(agent_text, self.phase)):
            self.rewrites += 1
            return self._rewrite_request(refusal)
        if self.repairs < OUTPUT_REPAIRS and (violation := _asked_of(self.output_check, agent_text)):
            self.repairs += 1
            return self._repair_request(violation, missing)
        if self.looks < SECOND_LOOKS and missing is None and (points := _asked_of(self.second_look, agent_text)):
            self.looks += 1
            return self._second_look_request(points)
        return None

    def _refusal(self, missing: str) -> HookJSONOutput:
        reason = (
            f"{missing.rstrip('.')}. This run is ONE-SHOT: ending your turn ends the run, there is no next "
            "turn and no scheduled wakeup, and everything you have done so far is discarded "
            "unrecorded. Finish the work in THIS turn — wait for any command you started to "
            f"complete — then write the result envelope ({required_keys_phrase(self.phase)}) as "
            "one plain JSON object, the last thing you write, with nothing after it."
        )
        logger.warning(
            "envelope stop gate refused a turn-end: phase=%s refused=%d limit=%d",
            self.phase,
            self.refused,
            self.limit,
        )
        return {
            "decision": "block",
            "reason": reason,
            "systemMessage": (
                f"teatree refused a turn-end on phase {self.phase!r}: no usable result envelope "
                f"({self.refused} of {self.limit} refusals used)."
            ),
        }

    def _second_look_request(self, points: str) -> HookJSONOutput:
        reason = (
            "You returned `hold`, and every finding it rests on was read, not shown: none carries a reproduction.\n"
            f"{points}\nLook at each once more. Run what shows it and put the command and its result in "
            "`reproduction`, or correct its kind. If nothing is left that the change must fix, return merge_safe. "
            "Then write the complete result envelope again as one plain JSON object, the last thing you write, with "
            "nothing after it. You are asked this once: a hold you return again stands, and the coder checks each "
            "point first."
        )
        logger.warning("envelope stop gate asked for a second look: phase=%s", self.phase)
        return {
            "decision": "block",
            "reason": reason,
            "systemMessage": "teatree asked once whether a hold without a reproduction stands.",
        }

    def _repair_request(self, violation: str, missing: str | None) -> HookJSONOutput:
        also_missing = f" {missing}" if missing else ""
        reason = (
            f"The recorder would refuse your result: {violation}.{also_missing} Correct exactly what is named, then "
            "write the complete result envelope again as one plain JSON object, the last thing you write, with "
            "nothing after it. This is the only correction you get: a second refusal fails the run."
        )
        logger.warning(
            "envelope stop gate sent a result back: phase=%s repairs=%d limit=%d",
            self.phase,
            self.repairs,
            OUTPUT_REPAIRS,
        )
        return {
            "decision": "block",
            "reason": reason,
            "systemMessage": f"teatree sent your result back to be corrected ({self.repairs} of {OUTPUT_REPAIRS}).",
        }

    def _rewrite_request(self, refusal: str) -> HookJSONOutput:
        answering = (
            "If you are answering rather than asking the admin to decide, drop the stop card and put the message in "
            "`answer`. "
        )
        reason = (
            f"The card checks refused your message to the owner: {refusal}. Rewrite it in plain words without "
            "internal ids: say what you checked, naming the ticket or pull request by its title instead of a "
            f"number. {answering if normalize_phase(self.phase) == 'coordinating' else ''}Then write the result "
            "envelope again as one plain JSON object, the last thing you write, with nothing after it."
        )
        logger.warning(
            "envelope stop gate sent an owner message back: phase=%s rewrites=%d limit=%d",
            self.phase,
            self.rewrites,
            OWNER_STOP_REWRITES,
        )
        return {
            "decision": "block",
            "reason": reason,
            "systemMessage": (
                f"teatree sent your owner message back to be rewritten ({self.rewrites} of {OWNER_STOP_REWRITES})."
            ),
        }


def _asked_of(check: Callable[[AgentResultBlob], str] | None, agent_text: str) -> str:
    """What *check* says of the result in *agent_text*; empty without a check or a readable result."""
    if check is None:
        return ""
    try:
        return check(parse_result(agent_text))
    except ResultEnvelopeError:
        return ""


def _owner_stop_refusal(agent_text: str, phase: str) -> str:
    """Why the card checks refuse the owner message in *agent_text*, or ``""`` when they do not or *phase* is silent."""
    if normalize_phase(phase) not in _OWNER_FACING_PHASES:
        return ""
    try:
        result = parse_result(agent_text)
    except ResultEnvelopeError:
        return ""
    error = owner_stop_error(result, owner_stop_misfit(result)) if "user_input_kind" in result else ""
    return owner_stop_refusal_reason(error) if is_owner_stop_refusal(error) else ""


def _missing_envelope_reason(agent_text: str, phase: str) -> str | None:
    """Why *agent_text* is not a recordable envelope for *phase*, or ``None``.

    Mirrors the recorder's own order — parse first, then the evidence gate — so a
    turn this allows is a turn the recorder accepts.
    """
    try:
        result = parse_result(agent_text)
    except ResultEnvelopeError as exc:
        cause = exc.__cause__
        if isinstance(cause, json.JSONDecodeError):
            source = agent_text.strip()
            excerpt = source[max(0, cause.pos - 30) : cause.pos + 30].replace("\n", "\\n")
            detail = cause.msg.removesuffix(" at")
            return f"Your result is not valid JSON: {detail}. Near: {excerpt!r}."
        return f"Your {exc}."
    if not result:
        return "Your output carries no JSON result envelope."
    evidence_error = check_evidence(result, phase)
    if evidence_error:
        return f"Your result envelope is missing this phase's evidence: {evidence_error}."
    return None


def _assistant_text(transcript_path: str) -> str:
    """Every assistant text block in the transcript, oldest first, newline-joined.

    The same projection the runner records as ``agent_text``, so the gate reads
    what the recorder will read. Fail-safe to ``""`` (which allows the turn) on a
    missing, unreadable, or malformed transcript.
    """
    if not transcript_path:
        return ""
    path = Path(transcript_path)
    if not path.is_file():
        return ""
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return ""
    return "\n".join(text for line in raw.splitlines() for text in _entry_texts(line))


def _entry_texts(raw_line: str) -> list[str]:
    """The assistant text blocks of one transcript JSONL line, or ``[]``."""
    line = raw_line.strip()
    if not line:
        return []
    try:
        entry = json.loads(line)
    except json.JSONDecodeError:
        return []
    if not isinstance(entry, dict):
        return []
    message = entry.get("message")
    if not isinstance(message, dict) or message.get("role") != "assistant":
        return []
    content = message.get("content")
    if not isinstance(content, list):
        return []
    return [
        str(block.get("text", ""))
        for block in content
        if isinstance(block, dict) and block.get("type") == "text" and block.get("text")
    ]


def envelope_stop_hooks(gate: EnvelopeStopGate) -> dict[Any, list[HookMatcher]]:
    """The ``ClaudeAgentOptions.hooks`` bundle that arms *gate* on a dispatch."""
    # The SDK's HookCallback takes the whole HookInput union; this callback is
    # registered on Stop alone, so its narrower parameter is sound here.
    callback = cast("HookCallback", gate.stop)
    return {"Stop": [HookMatcher(hooks=[callback])]}
