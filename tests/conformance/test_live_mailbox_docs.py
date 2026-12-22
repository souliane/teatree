"""Shipped mailbox entry points stay discoverable in the public docs."""

from pathlib import Path

from teatree.agents.live_mailbox_client import MailboxClient
from teatree.mcp.agent_mailbox import INSTRUCTIONS

_ROOT = Path(__file__).resolve().parents[2]


def test_attended_join_is_described() -> None:
    readme = (_ROOT / "README.md").read_text(encoding="utf-8")
    mailbox = (_ROOT / "docs/blueprint/agents-and-mailbox.md").read_text(encoding="utf-8")
    assert "docs/blueprint/agents-and-mailbox.md#live-agent-mailbox" in readme
    blueprint = (_ROOT / "docs/BLUEPRINT.md").read_text(encoding="utf-8")
    interactive = (_ROOT / "skills" / "interactive" / "references" / "factory-host-session.md").read_text(
        encoding="utf-8"
    )
    coordinating = (_ROOT / "skills" / "coordinating" / "SKILL.md").read_text(encoding="utf-8")
    for text in (mailbox, blueprint):
        assert "mcp serve --interactive" in text
        assert "accepted_inbox_read" in text
        assert "no live worker" in text
    assert "mcp serve --interactive" in interactive
    assert "agent_mailbox_send" in coordinating
    assert "agent_mailbox_wait" in coordinating
    assert "queued_in_inbox true" in mailbox.replace("`", "")
    assert "same key retry keeps waiting" in mailbox
    assert "queued_in_inbox false" in mailbox.replace("`", "")
    assert "same key retry returns it immediately" in mailbox
    assert "a new key sends a second copy" in mailbox.lower()


def test_mailbox_descriptions_include_the_worker_inbox() -> None:
    descriptions = (INSTRUCTIONS, MailboxClient.send.__doc__ or "")
    assert all("push-only peer has no inbox copy" not in text for text in descriptions)
    assert "inbox" in INSTRUCTIONS
    assert "inbox" in (MailboxClient.send.__doc__ or "")
    for text in descriptions:
        assert "not_accepted_in_time" in text
        assert "queued_in_inbox" in text
        assert "same key retry keeps waiting" in text
        assert "settled rejection" in text
        assert "same key retry returns it immediately" in text
        assert "queued_in_inbox true" in text.replace("`", "")
        assert "queued_in_inbox false" in text.replace("`", "")
