"""The agent mailbox checks of the smoke ticket: the run itself uses its mailbox tools and reports outcomes only."""

from teatree.smoke.smoke_check import Check

_NO_PEER = "With no live peer, record the row as blocked, evidence 'mailbox no peer'."
COORDINATOR_PEER = "the live coordinator peer"


def mailbox_peer(live_task: str) -> str:
    """The peer the send row addresses: the task the live-task setting names, else the coordinator."""
    return f"the live peer whose label ends with 'task {live_task}'" if live_task.isdecimal() else COORDINATOR_PEER


MAILBOX_CHECKS: tuple[Check, ...] = (
    Check(
        "mailbox-peers",
        "agent mailbox",
        f"Call agent_mailbox_peers, count the live peers and say whether {{send_peer}} is listed. {_NO_PEER}",
        "The peer listing, read only.",
        "the number of peers, never a label",
    ),
    Check(
        "mailbox",
        "agent mailbox",
        "Call agent_mailbox_send to {send_peer} with one fixed line and one key, then send the same "
        "line again with the same key. It worked when the first outcome is accepted_current_turn or "
        f"accepted_new_turn within 60 seconds and the repeat returns the first receipt, with the same id. {_NO_PEER}",
        "One test message.",
        "the outcome, the seconds waited and whether the repeat gave the same id, never the text",
    ),
    Check(
        "mailbox-inbox",
        "agent mailbox",
        "Call agent_mailbox_inbox once and count what it returns. An empty inbox is worked.",
        "This run's own inbox.",
        "the number of messages and the next cursor, never a text",
    ),
    Check(
        "mailbox-wait",
        "agent mailbox",
        "Call agent_mailbox_wait once with a timeout of 5 seconds. A timeout with no message is worked.",
        "This run's own inbox.",
        "the seconds waited and the number of messages",
    ),
)
