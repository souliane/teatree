"""The one standing conversation row a person's Slack conversations of one phase run on."""

from urllib.parse import quote

from teatree.utils.url_slug import SYNTHETIC_LOOP_UMBRELLA_URL

STANDING_CONVERSATION_PREFIX = f"{SYNTHETIC_LOOP_UMBRELLA_URL}#slack=standing/"
#: The requester key of the factory row the admins' one coordinator runs on; no sender id, empty or not, spells it.
FACTORY_ROW_KEY = "@factory"


def standing_conversation_anchor(*, overlay: str, phase: str, requester: str) -> str:
    """The ONE row every Slack conversation of *phase* one person has in *overlay* runs on; no message mints another.

    Each message's thread lives on its own task (``Task.slack_origin``) and on its thread binding,
    never on this row, so many threads share it without an answer crossing into another thread.
    Keyed on the requester because the row's ``requested_by`` decides whose credential and whose
    notifications its tasks use: two people never share one.
    """
    parts = "/".join(quote(part or "-", safe="") for part in (phase, overlay, requester))
    return f"{STANDING_CONVERSATION_PREFIX}{parts}/conversation"


def is_standing_conversation_anchor(issue_url: str) -> bool:
    return issue_url.startswith(STANDING_CONVERSATION_PREFIX)


def factory_row_anchor(*, overlay: str, phase: str) -> str:
    return standing_conversation_anchor(overlay=overlay, phase=phase, requester=FACTORY_ROW_KEY)


def is_factory_row_anchor(issue_url: str) -> bool:
    return issue_url.startswith(STANDING_CONVERSATION_PREFIX) and issue_url.endswith(
        f"/{quote(FACTORY_ROW_KEY, safe='')}/conversation"
    )
