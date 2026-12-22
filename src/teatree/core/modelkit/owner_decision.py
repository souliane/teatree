"""The closed set of decisions that earn an owner DM; everything else is factory work."""

import enum
from typing import Final

from teatree.types import AdminCardKind, card_kind


class AdminDecision(enum.StrEnum):
    """A decision only the owner can make. A question naming none is recorded internal."""

    CREDENTIALS = "credentials"
    MONEY_OR_PLAN = "money_or_plan"
    PUBLIC_POST = "public_post"
    IRREVERSIBLE = "irreversible"
    PRODUCT_SCOPE = "product_scope"
    ARCHITECTURE = "architecture"


#: The owner's four kept limits in the order a call that crosses several names them: the costliest first.
LIMITS_BY_COST = (
    AdminDecision.IRREVERSIBLE,
    AdminDecision.CREDENTIALS,
    AdminDecision.PUBLIC_POST,
    AdminDecision.MONEY_OR_PLAN,
)

#: The decisions whose card the one table lists, in the table's order.
ADMIN_RAISABLE_DECISIONS = tuple(
    decision for kind in AdminCardKind for decision in AdminDecision if card_kind("", decision) is kind
)
ALLOWED_CARD_KINDS: Final = frozenset(AdminCardKind)
#: The hard limits only an admin decides; a coordinator may settle the other raisable decisions.
ADMIN_KEPT_DECISIONS = frozenset(
    {
        AdminDecision.CREDENTIALS,
        AdminDecision.MONEY_OR_PLAN,
        AdminDecision.PUBLIC_POST,
        AdminDecision.IRREVERSIBLE,
    }
)
HELD_PR_MARKER_PREFIX = "owner-wait:held-pr:"
PLANNING_MARKER = AdminCardKind.PLANNING.value
DIFFERS_PREFIX = "Differs from your earlier answer:"
#: A halt card's count of attempts and tokens; the card composer keeps it word for word.
SPEND_PREFIX = "Stopped after "


#: A card of one of these asks for a permission or a post, so it names the item that is for.
TARGET_NAMING_DECISIONS: Final = frozenset({AdminDecision.CREDENTIALS, AdminDecision.PUBLIC_POST})


def planning_marker_ticket_pk(marker: str) -> int | None:
    """The ticket a planning card's ``planning:<ticket>:<topic>`` marker names, else ``None``."""
    if not marker.startswith(PLANNING_MARKER):
        return None
    ticket, separator, _topic = marker.removeprefix(PLANNING_MARKER).partition(":")
    return int(ticket) if separator and ticket.isdigit() else None


def admin_kept_decision(decision: AdminDecision | None) -> bool:
    return decision is None or decision in ADMIN_KEPT_DECISIONS


#: The raisable decisions outside the hard limits: an architecture or a product-scope call.
DESIGN_DECISIONS = tuple(decision for decision in AdminDecision if decision not in ADMIN_KEPT_DECISIONS)


def delegable_decision(decision: AdminDecision | None) -> bool:
    return decision in DESIGN_DECISIONS


OWNER_QUESTION_ROUTE = (
    "A recorded owner grant covering the subject (`mcp__teatree__grant_list`) answers it: proceed without asking. "
    "Otherwise ask the owner only via `mcp__teatree__question_record` with a `card` holding these fields, or by hand "
    "`t3 <overlay> questions record '<one question ending in ?>' --decision <kind> "
    "--checked '<fact>' --why '<one sentence on why you ask>' --blocker '<what stops you>' "
    '--options \'[{"label": "<answer>", "description": "<what happens next>", "recommended": true}, ...]\'`, '
    f"<kind> being one of {', '.join(ADMIN_RAISABLE_DECISIONS)} (an access or permission grant is credentials), "
    "listing every fact you checked first and 2 to 4 options with the recommended one first, or none; "
    "at most 120 words in all; plain English everywhere, quotes included (no ids, snake_case names, paths or "
    "commands); include `--proposed-text '<exact wording>'` for a rules-file change; decide everything else yourself."
)

OWNER_GRANT_ROUTE = (
    "a recorded owner grant covering its subject passes it: the owner's reply on Slack records one by itself"
)

OWNER_ANSWER_ROUTE = (
    "an owner answer arrives in its Slack thread; a coordinator may dismiss a settled architecture card "
    "with `t3 <overlay> questions dismiss <id> --reason '<evidence>'`; "
    f"a dispatched agent cannot dismiss a live owner card; {OWNER_GRANT_ROUTE}."
)


def owner_decision(value: object) -> AdminDecision | None:
    """*value* as an :class:`AdminDecision`, or ``None`` when it names none of the six."""
    try:
        return AdminDecision(str(value))
    except ValueError:
        return None


__all__ = [
    "ADMIN_KEPT_DECISIONS",
    "ADMIN_RAISABLE_DECISIONS",
    "ALLOWED_CARD_KINDS",
    "DESIGN_DECISIONS",
    "DIFFERS_PREFIX",
    "HELD_PR_MARKER_PREFIX",
    "OWNER_ANSWER_ROUTE",
    "OWNER_QUESTION_ROUTE",
    "TARGET_NAMING_DECISIONS",
    "AdminDecision",
    "admin_kept_decision",
    "delegable_decision",
    "owner_decision",
]


def is_agent_card_marker(marker: str) -> bool:
    return owner_decision(marker.partition(":")[0]) is not None
