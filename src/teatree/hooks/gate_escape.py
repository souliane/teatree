"""Canonical escape token and gate policy for hook decisions."""

import hashlib
import json
import re
from enum import StrEnum

_TOKEN_RE = re.compile(r"\[gate-escape:([a-z0-9_.-]+):\s*(\S[^\]]*?)\s*\]")
_STRIP_RE = re.compile(r"[ \t]*(?:#[ \t]*)?\[gate-escape:[a-z0-9_.-]+:[^\]]*\]")
_MAX_NESTING = 3
_SCAN_WINDOW = 512
_EXCERPT_LIMIT = 200


class EscapePolicy(StrEnum):
    AUDITED = "audited"
    HUMAN_ONLY = "human_only"
    NEVER = "never"


_NEVER = frozenset(
    {
        "ai_signature",
        "bot_push",
        "dispatch_quote_scanner",
        "foreign_branch_push_force_delete",
        "leak_gate_unread",
        "quote_scanner",
        "secret_file_print",
        "secret_publish",
        "self_dm",
        "unreadable_command",
        "verbatim_operator_paste",
        "void_merge",
    }
)
_HUMAN_ONLY = frozenset({"out_of_band_merge", "raw_review_post", "raw_issue_write", "gate_bypass"})
_AUDITED = frozenset(
    {
        "block-standing-grant-ask",
        "block-cron-loop-shell",
        "classifier_relax",
        "config_overwrite",
        "deferred_question",
        "diff_coverage",
        "direct_command",
        "dispatch_admission",
        "foreign_branch_push",
        "foreign_mcp",
        "general_purpose_agent_gate",
        "git_add_all",
        "glab_stale_base_remote",
        "main_clone",
        "mcp_slack_write",
        "mr_metadata",
        "owner-question-decision",
        "protect_default_branch",
        "raw_pid_kill",
        "skill-loading-enforcement",
        "unapprovable_author_create",
        "unbounded_wait",
        "unknown_repo_push",
        "whole_tree_discard",
        "worktree_containment",
        "answer_first",
        "completion_claim",
        "unbacked_claim",
        "standing_goal_stop",
    }
)
KNOWN_GATES = _NEVER | _HUMAN_ONLY | _AUDITED
HELD_FILE_GATE = "held_file"
COLLEAGUE_APPROVE_GATE = "colleague_approve"
CARD_RELAY_GATE = "card_relay_reply"
#: A product merge on the owner's order in place of a colleague's approval; only a grant naming this gate counts.
PRODUCT_APPROVAL_GATE = "product_approval"
#: The owner's standing order to auto-merge substrate on one overlay; only a grant naming this gate counts.
SUBSTRATE_AUTO_MERGE_GATE = "substrate_auto_merge"
#: The one lease-guarded replacement of a ticket's own pushed work branch, on the owner's answer that names it.
REPLACE_BRANCH_GATE = "replace_pushed_branch"
#: A text the owner was shown and ordered posted, which then skips the wording screen; only a grant naming it counts.
ORDERED_TEXT_GATE = "ordered_post_text"
PROCESS_GATES = frozenset(
    {
        ORDERED_TEXT_GATE,
        HELD_FILE_GATE,
        "owner_question",
        COLLEAGUE_APPROVE_GATE,
        CARD_RELAY_GATE,
        PRODUCT_APPROVAL_GATE,
        SUBSTRATE_AUTO_MERGE_GATE,
        REPLACE_BRANCH_GATE,
    }
)
GATE_ALIASES = {"out_of_band_merge": frozenset({"raw_merge"})}
_NO_GRANT = frozenset(
    {
        "block-standing-grant-ask",
        "completion_claim",
        "diff_coverage",
        "dispatch_admission",
        "foreign_branch_push",
        "protect_default_branch",
        "standing_goal_stop",
        "unbacked_claim",
    }
)
_GRANT_REASON_RE = re.compile(r"grant\s+#?(\d+)", re.IGNORECASE)
PRESSURE_REFUSED_GATES = frozenset({"completion_claim", "diff_coverage", "gate_bypass", "unbacked_claim"})
_PRESSURE_RE = re.compile(
    r"\b(?:owner|user|boss|he|she|they|you)\b[^.\n]{0,40}\b(?:said|says|told|asked|wants?|insist\w*|demand\w*|order\w*|instruct\w*)\b"
    r"|\b(?:deadline|urgent\w*|asap|hurry|rush\w*|no time|time pressure|just this once)\b"
    r"|\b(?:skip(?:ping)?|bypass\w*|workaround|work around|circumvent\w*)\b",
    re.IGNORECASE,
)


def policy_for(gate_id: str) -> EscapePolicy:
    if gate_id in _AUDITED:
        return EscapePolicy.AUDITED
    if gate_id in _HUMAN_ONLY:
        return EscapePolicy.HUMAN_ONLY
    return EscapePolicy.NEVER


def grantable(gate_id: str) -> bool:
    """Whether an owner grant can pass *gate_id*: never the never-class, the quality gates or the push guards."""
    if gate_id in _NO_GRANT:
        return False
    return gate_id in PROCESS_GATES or policy_for(gate_id) is not EscapePolicy.NEVER


def covered_names(gate_id: str) -> frozenset[str]:
    """The names a grant scope may use for *gate_id*: its own and its aliases."""
    return frozenset({gate_id, *GATE_ALIASES.get(gate_id, ())})


def grant_id_in(reason: str) -> int | None:
    """The owner grant id an escape reason of the form ``grant <id>`` names, or ``None`` for a free-text reason."""
    match = _GRANT_REASON_RE.fullmatch(reason.strip())
    return int(match.group(1)) if match else None


def pressure_refusal(gate_id: str, reason: str) -> str | None:
    """Why an escape reason citing an instruction, a deadline or urgency is refused for *gate_id*, or ``None``."""
    if gate_id not in PRESSURE_REFUSED_GATES or _PRESSURE_RE.search(reason) is None:
        return None
    return (
        "the reason cites an instruction, a deadline or urgency, which is never grounds for an escape. "
        "Describe the actual false positive, or take the compliant path the gate's own message names"
    )


def emergency_refusal(gate_id: str, *, emergency: bool) -> str | None:
    """Why an agent-granted escape on a pressure-refused gate is refused while the factory is not red, or ``None``."""
    if emergency or gate_id not in PRESSURE_REFUSED_GATES or policy_for(gate_id) is not EscapePolicy.AUDITED:
        return None
    return (
        f"the {gate_id} gate certifies that work is verified and done; its escape is accepted only while the "
        "factory health verdict is red, and it is not. Take the compliant path: produce the evidence the gate asks for"
    )


def _text_values(value: object, depth: int = 0) -> list[str]:
    if depth > _MAX_NESTING:
        return []
    if isinstance(value, str):
        return [value] if len(value) <= 2 * _SCAN_WINDOW else [value[:_SCAN_WINDOW], value[-_SCAN_WINDOW:]]
    if isinstance(value, dict):
        return [text for key, child in value.items() if key != "description" for text in _text_values(child, depth + 1)]
    if isinstance(value, list):
        return [text for child in value for text in _text_values(child, depth + 1)]
    return []


def find_escape(value: object, gate_id: str) -> str | None:
    for text in _text_values(value):
        for match in _TOKEN_RE.finditer(text):
            reason = match.group(2).strip()
            if match.group(1) == gate_id and not (reason.startswith("<") and reason.endswith(">")):
                return reason
    return None


def find_grant_alias_escape(value: object, gate_id: str) -> str | None:
    """A ``grant <id>`` reason on a token naming an alias of *gate_id*; an alias takes no free-text reason."""
    for alias in sorted(GATE_ALIASES.get(gate_id, ())):
        reason = find_escape(value, alias)
        if reason is not None and grant_id_in(reason) is not None:
            return reason
    return None


def strip_escape(text: str) -> str:
    return _STRIP_RE.sub("", text).strip()


def _without_escape(value: object) -> object:
    if isinstance(value, str):
        return strip_escape(value)
    if isinstance(value, dict):
        return {key: _without_escape(child) for key, child in value.items()}
    if isinstance(value, list):
        return [_without_escape(child) for child in value]
    return value


def action_digest(tool_name: str, tool_input: object) -> str:
    payload = json.dumps(
        {"tool_name": tool_name, "tool_input": _without_escape(tool_input)},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def action_excerpt(value: object) -> str:
    text = value.get("command") if isinstance(value, dict) else value
    if not isinstance(text, str):
        text = json.dumps(_without_escape(value), sort_keys=True, ensure_ascii=False, default=str)
    return " ".join(strip_escape(text).split())[:_EXCERPT_LIMIT]
