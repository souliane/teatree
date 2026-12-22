"""``t3 <overlay> grant`` — the owner's recorded words, and every use of them.

A grant is the owner's order quoted word for word with its source. Only the listener records owner grants from the
verified owner's messages; ``record`` runs only in a person's own terminal, never in an agent. A grant whose quote is
not found in the factory's record of its source is kept and listed, and opens nothing.

Non-zero exits use ``raise SystemExit(N)`` — this runs under Django's ``call_command``.
"""

from typing import Annotated

import typer
from django_typer.management import TyperCommand, command

from teatree.core.answering.owner_grant_repair import repair_recorded_grants
from teatree.core.management.commands.owner_action_auth import direct_owner_action
from teatree.core.models.owner_grant import ALL_GATES, GrantScope, OwnerGrant, OwnerGrantError
from teatree.core.models.owner_grant_use import OwnerGrantUse

_AGENT_REFUSAL = (
    "  refusing: only the Slack listener and a person's own terminal record owner grants; "
    "the owner's reply on Slack records one by itself"
)

_GATE_HELP = f"A gate the grant covers; repeat it. Default {ALL_GATES!r}: all of them."
_SOURCE_HELP = "slack:<channel>:<message ts>, a session note, or a ledger line."


class Command(TyperCommand):
    @command()
    def record(
        self,
        quote: Annotated[str, typer.Option("--quote", help="The owner's words, word for word.")],
        source: Annotated[str, typer.Option("--source", help=_SOURCE_HELP)],
        gate: Annotated[list[str] | None, typer.Option("--gate", help=_GATE_HELP)] = None,
        subject: Annotated[str, typer.Option("--subject", help="The URL it covers; omit for all.")] = "",
        by: Annotated[str, typer.Option("--by", help="Who records it; defaults to this session.")] = "",
    ) -> None:
        """Record one grant from a person's own terminal; an agent, an empty quote or an empty source is refused."""
        if not direct_owner_action():
            self.stderr.write(_AGENT_REFUSAL)
            raise SystemExit(2)
        recorder = by or "cli"
        scope = GrantScope(gates=tuple(gate or (ALL_GATES,)), subject=subject)
        try:
            grant = OwnerGrant.objects.record(quote=quote, source=source, recorded_by=recorder, scope=scope)
        except OwnerGrantError as exc:
            self.stderr.write(f"  refusing: {exc}")
            raise SystemExit(2) from None
        mark = "found" if grant.quote_found else "NOT FOUND in its source (kept, opens nothing)"
        self.stdout.write(f"  recorded grant {grant.pk}: quote {mark}")

    @command()
    def repair(
        self,
        *,
        apply: Annotated[bool, typer.Option("--apply", help="Write the changes; without it, only list them.")] = False,
    ) -> None:
        """List the listener grants that differ from what their card showed; ``--apply`` is refused like ``record``."""
        if apply and not direct_owner_action():
            self.stderr.write(_AGENT_REFUSAL)
            raise SystemExit(2)
        repairs = repair_recorded_grants(apply=apply)
        for repair in repairs:
            self.stdout.write(f"  {repair}")
        self.stdout.write(f"  {len(repairs)} grant(s) {'repaired' if apply else 'to repair (dry run)'}")

    @command()
    def list(
        self,
        *,
        uses: Annotated[bool, typer.Option("--uses", help="Also list every use of each grant.")] = False,
    ) -> None:
        """List the recorded grants, newest first, with the found mark and the scope."""
        for grant in OwnerGrant.objects.all():
            mark = "found" if grant.quote_found else "NOT FOUND"
            scope = f"gates={','.join(grant.gates)} subject={grant.subject or 'all'}"
            self.stdout.write(
                f"  #{grant.pk} [{mark}] {scope} by {grant.recorded_by} at {grant.said_at:%Y-%m-%d %H:%M}"
                f" from {grant.source}: {' '.join(grant.quote.split())}"
            )
        if uses:
            for use in OwnerGrantUse.objects.select_related("grant"):
                mark = "verified" if use.verified else "UNVERIFIED"
                where = use.subject or "any subject"
                self.stdout.write(
                    f"  use of #{use.grant.pk}: {use.gate} by {use.actor} on {where} [{mark}]"
                    f" at {use.used_at:%Y-%m-%d %H:%M}"
                )
