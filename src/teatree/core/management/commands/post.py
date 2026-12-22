"""``t3 <overlay> post`` — edit or delete a Slack message the factory bot itself posted, or take back its reaction.

Every verb reads Slack first and touches only what Slack says the bot wrote or placed; a thread parent that
people replied to is never deleted. The change goes out under the bot token through
:class:`~teatree.core.publishing.own_message_egress.OwnMessageEgress` — the send-proxy, posture gate and audit rows
``notify post`` and ``notify react`` use — and the old text is written to the audit ledger first, so the text is
the undo. ``--dry-run`` reads and checks, then changes nothing. ``review-sweep`` only lists what ``unreact`` should
take back (``docs/blueprint/review-flow.md``).
"""

import datetime as dt
from typing import Annotated

import typer
from django.utils import timezone
from django_typer.management import TyperCommand, command, initialize

from teatree.core.backend_factory import messaging_from_overlay
from teatree.core.on_behalf_egress import OnBehalfPostBlockedError
from teatree.core.publishing.own_message_egress import (
    CLI_POST_EDIT_ACTION,
    OwnMessage,
    OwnMessageEgress,
    OwnMessageRequest,
    OwnReactionBackend,
)
from teatree.core.review.review_flow import ReviewState
from teatree.core.review.review_sweep import SweepRow, sweep_review_messages, sweep_reviewed_merge_requests
from teatree.core.send_proxy import SendBlockedError
from teatree.types import RawAPIDict
from teatree.utils.stdin_text import text_or_stdin


def _sweep_lines(row: SweepRow) -> list[str]:
    where = f"{row.channel} {row.ts} ({', '.join(row.merge_requests)}; {', '.join(row.states) or 'unread'})"
    if row.unread:
        return [f"unread: {where}: {row.unread}"]
    return [
        f"remove :{emoji}: {where}: post unreact --channel {row.channel} --ts {row.ts} --emoji {emoji}"
        for emoji in row.remove
    ]


_OWED = {
    ReviewState.COMMENTS_PENDING: "blockers recorded and not on the forge: {url}",
    ReviewState.APPROVABLE: "approval owed at the current head: {url}",
}
_PREVIEW_CHARS = 80
_THREAD_HELP = "Thread root ``ts``, to locate a reply (the author is still read from Slack)."


class Command(TyperCommand):
    @initialize()
    def init(self) -> None:
        """``t3 <overlay> post`` group root."""

    @command()
    def delete(
        self,
        *,
        channel: Annotated[str, typer.Option("--channel", help="Channel or DM id the message is in.")] = "",
        ts: Annotated[str, typer.Option("--ts", help="Timestamp ``ts`` of the message to delete.")] = "",
        thread_ts: Annotated[str, typer.Option("--thread-ts", help=_THREAD_HELP)] = "",
        dry_run: Annotated[bool, typer.Option("--dry-run", help="Read and check, then print what would go.")] = False,
    ) -> str:
        """Delete one Slack message the factory bot posted (exit 0 when deleted or already gone)."""
        self._require_locator(channel, ts)
        request = OwnMessageRequest(channel.strip(), ts.strip(), channel.strip(), "cli_post_delete", thread_ts.strip())
        return self._run(request, dry_run=dry_run)

    @command()
    def edit(
        self,
        *,
        channel: Annotated[str, typer.Option("--channel", help="Channel or DM id the message is in.")] = "",
        ts: Annotated[str, typer.Option("--ts", help="Timestamp ``ts`` of the message to edit.")] = "",
        text: Annotated[str, typer.Option("--text", help="The new mrkdwn text. Use ``-`` to read it from stdin.")] = "",
        thread_ts: Annotated[str, typer.Option("--thread-ts", help=_THREAD_HELP)] = "",
        dry_run: Annotated[
            bool, typer.Option("--dry-run", help="Read and check, then print what would change.")
        ] = False,
    ) -> str:
        """Replace the text of one Slack message the factory bot posted (exit 0 when edited)."""
        text = text_or_stdin(text)
        self._require_locator(channel, ts)
        if not text.strip():
            self.stderr.write("--text must not be empty")
            raise SystemExit(2)
        request = OwnMessageRequest(
            channel.strip(), ts.strip(), channel.strip(), CLI_POST_EDIT_ACTION, thread_ts.strip(), new_text=text
        )
        return self._run(request, dry_run=dry_run)

    @command()
    def unreact(
        self,
        *,
        channel: Annotated[str, typer.Option("--channel", help="Channel or DM id the message is in.")] = "",
        ts: Annotated[str, typer.Option("--ts", help="Timestamp ``ts`` of the message, a thread reply included.")] = "",
        emoji: Annotated[str, typer.Option("--emoji", help="The reaction to take back, with or without colons.")] = "",
        dry_run: Annotated[bool, typer.Option("--dry-run", help="Read and check, then print what would go.")] = False,
    ) -> str:
        """Take back one reaction the factory placed (exit 0 when removed)."""
        self._require_locator(channel, ts)
        if not emoji.strip(" :"):
            self.stderr.write("--emoji must not be empty")
            raise SystemExit(2)
        egress = self._slack_egress()
        locator = {"channel": channel.strip(), "ts": ts.strip(), "emoji": emoji}
        try:
            if dry_run:
                return f"dry run: would remove {egress.inspect_own_reaction(**locator).preview}"
            removed = egress.remove_own_reaction(**locator, target=channel.strip(), action="cli_post_unreact")
        except (OnBehalfPostBlockedError, SendBlockedError) as blocked:
            self.stderr.write(str(blocked))
            raise SystemExit(2) from blocked
        except (OSError, RuntimeError) as failed:
            self.stderr.write(str(failed))
            raise SystemExit(1) from failed
        return f"removed {removed.preview}"

    @command(name="review-sweep")
    def review_sweep(
        self,
        *,
        days: Annotated[int, typer.Option("--days", help="How many days of review-request messages to read.")] = 7,
    ) -> str:
        """List the factory's review reactions that are false and the approvals owed; reads only, changes nothing."""
        backend = messaging_from_overlay()
        if not isinstance(backend, OwnReactionBackend):
            self.stderr.write("the messaging backend cannot tell the factory's own reactions apart")
            raise SystemExit(1)
        since = timezone.now() - dt.timedelta(days=days)
        rows = sweep_review_messages(backend, since=since)
        lines = [line for row in rows if not row.clean for line in _sweep_lines(row)]
        lines += [
            _OWED[owed.state].format(url=owed.merge_request) for owed in sweep_reviewed_merge_requests(since=since)
        ]
        return "\n".join(lines or [f"nothing to sweep in {len(rows)} message(s)"])

    def _require_locator(self, channel: str, ts: str) -> None:
        for option, value in (("--channel", channel), ("--ts", ts)):
            if not value.strip():
                self.stderr.write(f"{option} must not be empty")
                raise SystemExit(2)

    def _slack_egress(self) -> OwnMessageEgress:
        backend = messaging_from_overlay(None)
        if backend is None or getattr(type(backend), "is_noop", False):
            self.stderr.write("this overlay carries no Slack messaging transport, so nothing was changed")
            raise SystemExit(1)
        return OwnMessageEgress(backend)

    def _run(self, request: OwnMessageRequest, *, dry_run: bool) -> str:
        message: OwnMessage | None
        response: RawAPIDict | None = None
        egress = self._slack_egress()
        try:
            if dry_run:
                message = egress.inspect_own(request)
            elif change := egress.change_own(request):
                message, response = change.message, change.response
            else:
                message = None
        except (OnBehalfPostBlockedError, SendBlockedError) as blocked:
            self.stderr.write(str(blocked))
            raise SystemExit(2) from blocked
        except (OSError, RuntimeError) as failed:
            self.stderr.write(str(failed))
            raise SystemExit(1) from failed
        return self._answer(request, message, response, dry_run=dry_run)

    def _answer(
        self, request: OwnMessageRequest, message: OwnMessage | None, response: RawAPIDict | None, *, dry_run: bool
    ) -> str:
        verb, done = ("delete", "deleted") if request.deleting else ("edit", "edited")
        if message is None or (response is not None and response.get("error") == "message_not_found"):
            gone = f"already gone: no message {request.ts} in {request.channel}, nothing to {verb}"
            if request.deleting:
                return gone
            self.stderr.write(gone)
            raise SystemExit(1)
        replacement = "" if request.new_text is None else f" -> {request.new_text[:_PREVIEW_CHARS]!r}"
        if dry_run:
            return f"dry run: would {verb} {message.preview}{replacement}"
        if response is None or not response.get("ok"):
            self.stderr.write(f"{verb} failed: {(response or {}).get('error') or 'unknown_error'}")
            raise SystemExit(1)
        return f"{done} {message.preview}{replacement}\nslack: {response}"
