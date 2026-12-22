import asyncio
from dataclasses import dataclass
from pathlib import Path
from time import monotonic

from teatree.agents.live_delivery import MailboxIdentity, SendReceipt
from teatree.agents.live_mailbox import LiveMailboxBroker
from teatree.agents.live_mailbox_client import MailboxClient
from tests.teatree_live_control.live_worker_kit import WAIT_SECONDS, until

SEND_WAIT_SECONDS = 5.0
PROMPT_RETURN_SECONDS = 2.0
SENT_TEXT = "are you still there"


@dataclass(frozen=True)
class DisconnectedSend:
    settled: SendReceipt
    returned_after: float
    later: SendReceipt
    queued_texts: list[str]


def _queued_texts(broker: LiveMailboxBroker, address: str) -> list[str]:
    with broker._lock:
        return [row["text"] for row in broker._by_address[address].inbox]


async def _send_while_the_recipient_disconnects(
    broker: LiveMailboxBroker, sender: MailboxIdentity, recipient: MailboxIdentity
) -> DisconnectedSend:
    client = MailboxClient(sender.socket_path, sender.token)
    started = monotonic()
    sending = asyncio.create_task(
        client.send(recipient.address, SENT_TEXT, "disconnect-1", timeout_seconds=SEND_WAIT_SECONDS)
    )
    await until(lambda: bool(_queued_texts(broker, recipient.address)), "the message to be queued in the inbox")
    queued_texts = _queued_texts(broker, recipient.address)
    broker.unregister(recipient.address)
    async with asyncio.timeout(WAIT_SECONDS):
        settled = await sending
    returned_after = monotonic() - started
    later = await client.send(recipient.address, "anyone there", "disconnect-2", timeout_seconds=SEND_WAIT_SECONDS)
    return DisconnectedSend(settled, returned_after, later, queued_texts)


def test_a_recipient_that_disconnects_during_a_send_settles_it_as_session_closed(live_dir: Path) -> None:
    with LiveMailboxBroker(runtime_dir=live_dir) as broker:
        sender = broker.register(room="ticket-1", harness="claude_sdk", label="sender")
        recipient = broker.register(room="ticket-1", harness="claude_sdk", label="recipient")

        sent = asyncio.run(_send_while_the_recipient_disconnects(broker, sender, recipient))

        remaining = [peer["address"] for peer in broker.identities()]

    assert sent.queued_texts == [SENT_TEXT]
    assert (sent.settled["outcome"], sent.settled["code"], sent.settled["queued_in_inbox"]) == (
        "rejected",
        "session_closed",
        False,
    )
    assert sent.settled["id"] > 0
    assert sent.returned_after < PROMPT_RETURN_SECONDS < SEND_WAIT_SECONDS
    assert remaining == [sender.address]
    assert (sent.later["outcome"], sent.later["code"], sent.later["queued_in_inbox"]) == (
        "rejected",
        "session_closed",
        False,
    )
