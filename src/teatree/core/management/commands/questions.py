"""``t3 teatree questions`` — manage the open-question backlog.

Three subcommands operate on the durable :class:`DeferredQuestion` queue
populated when availability=away (BLUEPRINT §17.1 invariant 9):

* ``t3 teatree questions list`` — print pending questions, oldest first.
* ``t3 teatree questions answer <id> <answer>`` — resolve a question with a
    user answer; writes a :class:`DeferredQuestionAudit` row.
* ``t3 teatree questions dismiss <id> [--reason ...]`` — dismiss a question
    the user no longer wants to answer; writes an audit row.
* ``t3 teatree questions apply-recorded <id> <option>`` — carry out the owner's
    recorded rule on the one card shape it covers, from a person's own CLI session.
* ``t3 teatree questions reachability`` — which automated resolvers can decide
    each pending row, and how many can be decided by none.
* ``t3 teatree questions resurface`` — re-post the pending backlog to the
    user's Slack DM (the away→present drain): returning from away never
    silently swallows questions. Reuses :func:`teatree.core.notify.notify_user`
    so each question is delivered at-most-once (idempotent ``BotPing``
    ledger) and routed through the per-overlay bot.

The list/answer/dismiss flow is the chat-only operator's parallel of
the interactive ``AskUserQuestion`` reply — the user resolves at their
own pace; the agent reads pending questions back via the same model
on its next turn.
"""

import datetime as dt
from collections import Counter
from typing import IO, Annotated, cast

import typer
from django.db import transaction
from django.utils import timezone
from django_typer.management import command, initialize

from teatree.agents.invoking_ticket import resolve_invoking_ticket
from teatree.core.answering.grant_answer import answer_with_grant
from teatree.core.answering.question_coordinator import coordinate_answer
from teatree.core.answering.question_dismissal import dismiss_each
from teatree.core.answering.recorded_rule import RecordedRuleRefusedError, apply_recorded_rule
from teatree.core.machine_output import MachineOutputCommand, emit
from teatree.core.management.commands._questions_record_support import (
    PLANNING_MARKER,
    QuestionRecorder,
    hand_to_coordinator,
    named_subject,
    parsed_options,
    recorded_marker,
)
from teatree.core.management.commands.owner_action_auth import (
    HumanSessionRefusedError,
    direct_owner_action,
    require_human_session,
)
from teatree.core.management.question_tables import (
    DeferredQuestionRow,
    QuestionReachRow,
    deferred_question_rows,
    render_questions_table,
    render_reachability_table,
)
from teatree.core.modelkit.card_option import ALLOWABLE_GATES
from teatree.core.modelkit.owner_decision import (
    ADMIN_RAISABLE_DECISIONS,
    OWNER_ANSWER_ROUTE,
    OWNER_GRANT_ROUTE,
    AdminDecision,
    owner_decision,
)
from teatree.core.modelkit.question_card import QuestionCard
from teatree.core.modelkit.recorded_rule import RecordedRule
from teatree.core.models.deferred_question import DeferredQuestion, DeferredQuestionAudit, DeferredQuestionError
from teatree.core.notify_question_drains import NIGHT_HOLD, drain_deferred_questions, owner_quiet_now
from teatree.loop.owner_card_answer import answer_cards_as_owner, keep_owner_words
from teatree.loop.scanners.override_lift import OVERRIDE_LIFT_RULE
from teatree.utils.agent_spawn_marker import is_dispatched_agent_process
from teatree.utils.stdin_text import text_or_stdin

_RECORDED_RULES: tuple[RecordedRule, ...] = (OVERRIDE_LIFT_RULE,)


class Command(MachineOutputCommand):
    @initialize()
    def init(self) -> None:
        """``t3 teatree questions`` group root."""

    @command()
    def coordinate(
        self,
        question_id: int,
        text: Annotated[str, typer.Argument(help="The exact recorded owner answer.")],
        *,
        basis: Annotated[int, typer.Option("--basis", help="The owner-answered question to cite.")],
    ) -> str:
        """Reuse an exact owner answer for the same architecture question from an operator session."""
        text = text_or_stdin(text)
        if is_dispatched_agent_process():
            self.stderr.write("a dispatched agent cannot coordinate an owner answer")
            raise SystemExit(2)
        row = DeferredQuestion.objects.filter(pk=question_id).first()
        cited = DeferredQuestion.objects.filter(pk=basis).first()
        if row is None or cited is None or not text.strip() or coordinate_answer(row, cited, text) is None:
            self.stderr.write("question or owner basis is missing, settled, or not an exact architecture match")
            raise SystemExit(2)
        return f"coordinated #{question_id} from owner question #{basis}."

    @command(name="apply-recorded")
    def apply_recorded(
        self,
        question_id: int,
        text: Annotated[str, typer.Argument(help="The recorded option to apply.")],
        *,
        resolver_id: Annotated[str, typer.Option("--resolver", help="Identity of the resolver (audit trail).")] = "",
    ) -> str:
        """Apply the owner's recorded rule to one owner card, from a person's own CLI session.

        Covers only a card shape the owner already ruled on for every instance: today, a manual override
        whose stated condition has cleared ("Lift it"). A card on an admin-only limit (spending money,
        irreversible loss of work, a wider security posture or credential use, anything said to a colleague
        in their name), an action card, a directive's ratification, and any producer or option the table
        does not list stay their own tap in Slack.

        The session check reads the CLI lane and the session id; it leaves two gaps, accepted:
        - a sub-agent of this session cannot be told apart from the session itself
        - a scheduled tick inside this session cannot be told apart from a live human turn
        """
        text = text_or_stdin(text)
        try:
            row = apply_recorded_rule(
                question_id, text, rules=_RECORDED_RULES, session_id=require_human_session(), resolver_id=resolver_id
            )
        except (HumanSessionRefusedError, RecordedRuleRefusedError) as refusal:
            self.stderr.write(str(refusal))
            raise SystemExit(2) from refusal
        return f"applied the recorded rule to #{row.pk}: {row.answer_text}."

    @command()
    def measure(
        self,
        *,
        days: Annotated[int, typer.Option("--days", help="Count cards created in the last N days.")] = 7,
        json_output: Annotated[bool, typer.Option("--json", help="Emit daily kind counts as JSON.")] = False,
    ) -> list[dict[str, str | int | bool]]:
        """Count the owner cards that have a Slack mirror, grouped by creation day and kind."""
        if days < 1:
            self.stderr.write("--days must be positive")
            raise SystemExit(2)
        counts: Counter[tuple[str, str]] = Counter()
        rows = DeferredQuestion.objects.filter(
            audience=DeferredQuestion.Audience.ADMIN_QUESTION,
            created_at__gte=timezone.now() - dt.timedelta(days=days),
        ).exclude(slack_ts="")
        for row in rows:
            day = timezone.localtime(row.created_at).date().isoformat()
            kind = str(row.evidence.get("decision", "")) if isinstance(row.evidence, dict) else ""
            counts[day, kind] += 1
        payload: list[dict[str, str | int | bool]] = [
            {"day": day, "kind": kind, "count": count, "unexpected": kind not in ADMIN_RAISABLE_DECISIONS}
            for (day, kind), count in sorted(counts.items())
        ]
        self.print_result = False
        emit(
            payload,
            json_output=json_output,
            out=cast("IO[str]", self.stdout),
            err=cast("IO[str]", self.stderr),
            human="\n".join(f"{row['day']} {row['kind'] or 'unknown'}: {row['count']}" for row in payload)
            or "no mirrored owner cards.",
        )
        return payload

    @command()
    # ast-grep-ignore: ac-django-no-complexity-suppressions
    def record(  # noqa: PLR0913 — django-typer command: every parameter is one flag of the `questions record` surface
        self,
        question: Annotated[str, typer.Argument(help="The question text.")],
        *,
        options_json: Annotated[
            str,
            typer.Option(
                "--options",
                help='JSON list of 2 to 4 options, {"label", "description", "recommended"}; the recommended one first.',
            ),
        ] = "",
        dedupe_marker: Annotated[
            str,
            typer.Option(
                "--dedupe-marker",
                help="Escalate-once scope; an open question already carrying it is returned unchanged.",
            ),
        ] = "",
        decision: Annotated[
            str,
            typer.Option(
                "--decision",
                help=(
                    f"Only for a decision an admin is asked about: {', '.join(ADMIN_RAISABLE_DECISIONS)}. "
                    "Absent: internal."
                ),
            ),
        ] = "",
        checked: Annotated[
            list[str] | None,
            typer.Option(
                "--checked", help="A fact you checked before asking; repeat per fact. Required with --decision."
            ),
        ] = None,
        why: Annotated[
            str,
            typer.Option("--why", help="One sentence the owner reads: why you ask. Required with --decision."),
        ] = "",
        blocker: Annotated[
            str,
            typer.Option("--blocker", help="What stops you deciding; kept for operators, never shown to the owner."),
        ] = "",
        proposed_text: Annotated[
            str,
            typer.Option("--proposed-text", help="Card text: a rules-file wording, or a planner's other decisions."),
        ] = "",
        subject_url: Annotated[
            str,
            typer.Option("--subject-url", help="The merge request or issue the card is about; see --subject-title."),
        ] = "",
        subject_title: Annotated[
            str, typer.Option("--subject-title", help="Its title as the owner reads it; alone, a factory matter.")
        ] = "",
        allows_gate: Annotated[
            str,
            typer.Option("--allows-gate", help=f"A yes opens it on --subject-url: {', '.join(ALLOWABLE_GATES)}."),
        ] = "",
        subject_head: Annotated[
            str, typer.Option("--subject-head", help="The commit of that merge request, when the card binds to it.")
        ] = "",
    ) -> str:
        """Record a question by hand — the agent-facing capture surface.

        ``--dedupe-marker`` is the column the scanners set, so a row recorded here
        collapses onto the scanner's row for one underlying signal. ``--decision`` is
        the deny-by-default allowlist: only a named owner decision, with ``--checked`` facts,
        ``--why`` and ``--blocker``, reaches the owner's DM as a short card (``--options`` become its buttons),
        and its marker defaults to ``<decision>:<question fingerprint>`` so the same question is never asked twice.

        There is no ``--tool-use-id`` or ``--session``: both identify a harness call,
        and the ``AskUserQuestion`` PreToolUse hook records its own rows directly and sets them there.
        """
        kind = owner_decision(decision) if decision else None
        if kind is AdminDecision.PRODUCT_SCOPE and not dedupe_marker.startswith(PLANNING_MARKER):
            return hand_to_coordinator(question, self.stderr)
        dedupe_marker = recorded_marker(question, decision, kind, dedupe_marker, self.stderr)
        card = (
            None
            if kind is None
            else QuestionCard(
                decision=kind,
                checked=tuple(checked or ()),
                blocker=blocker,
                why=why,
                options=parsed_options(options_json, self.stderr),
                quoted=proposed_text,
                about=named_subject(subject_url, subject_title, head=subject_head),
                allows_gate=allows_gate,
            )
        )
        return QuestionRecorder(resolve_invoking_ticket(), self.stderr).record(
            question, card, options_json, dedupe_marker
        )

    @command(name="list")
    def list_pending(
        self,
        *,
        all_rows: Annotated[
            bool,
            typer.Option("--all/--pending", help="Include answered/dismissed rows."),
        ] = False,
        json_output: Annotated[
            bool,
            typer.Option("--json", help="Emit the open questions as JSON instead of the human view."),
        ] = False,
    ) -> list[DeferredQuestionRow]:
        """List open questions, oldest first."""
        rows = list(DeferredQuestion.objects.order_by("-created_at")) if all_rows else list(DeferredQuestion.pending())
        payload = deferred_question_rows(rows)
        self.print_result = False
        emit(
            payload,
            json_output=json_output,
            out=cast("IO[str]", self.stdout),
            err=cast("IO[str]", self.stderr),
            human=render_questions_table(rows) if rows else "no open questions.",
        )
        return payload

    @command()
    def reachability(
        self,
        *,
        json_output: Annotated[
            bool,
            typer.Option("--json", help="Emit the reachability rows as JSON instead of the human view."),
        ] = False,
    ) -> list[QuestionReachRow]:
        """Report which automated resolvers can decide each pending question.

        A row with no resolver is one only a human can clear.
        """
        from teatree.loop.question_drain import question_reachability

        payload: list[QuestionReachRow] = [
            {
                "id": reach.question_id,
                "has_subject": reach.has_subject,
                "resolvers": {name: str(verdict) for name, verdict in reach.decisions.items()},
            }
            for reach in question_reachability()
        ]
        self.print_result = False
        emit(
            payload,
            json_output=json_output,
            out=cast("IO[str]", self.stdout),
            err=cast("IO[str]", self.stderr),
            human=render_reachability_table(payload) if payload else "no pending questions.",
        )
        return payload

    @command()
    def answer(
        self,
        question_id: int,
        text: Annotated[str, typer.Argument(help="The user's answer.")],
        *,
        resolver_id: Annotated[
            str,
            typer.Option("--resolver", help="Identity of the resolver (audit trail)."),
        ] = "",
        also: Annotated[
            list[int] | None,
            typer.Option("--also", help="Another question this same answer resolves (repeatable)."),
        ] = None,
        agent_surface: Annotated[bool, typer.Option("--agent-surface", hidden=True)] = False,
    ) -> str:
        """Resolve pending internal questions; an owner question is answered in its Slack thread.

        ``--also`` exists because one decision routinely settles several questions:
        a loop that cannot act on an ambiguous instruction files a clarifying question
        per facet, and the operator answers all of them with one sentence. Retyping
        that sentence per id costs a container round-trip each and invites the answers
        to drift apart in wording, which later reads as four different decisions.

        The id stays positional so ``answer <id> <text>`` is unchanged; the extra ids
        are options because a greedy list would swallow the answer text.

        Each id is consumed in its OWN transaction, so one already-resolved id skips
        rather than rolling back the rest.
        """
        text = text_or_stdin(text)
        if not text.strip():
            self.stderr.write("answer text must not be empty")
            raise SystemExit(2)
        targets = [question_id, *(also or [])]
        owner_rows = DeferredQuestion.objects.filter(pk__in=targets, audience=DeferredQuestion.Audience.ADMIN_QUESTION)
        granted = [
            row.pk
            for row in owner_rows.order_by("pk")
            if row.is_pending and answer_with_grant(row, text, actor=resolver_id or "questions answer")
        ]
        if refused := sorted(set(owner_rows.values_list("pk", flat=True)) - set(granted)):
            self.stderr.write(f"{', '.join(f'#{pk}' for pk in refused)}: {OWNER_ANSWER_ROUTE}")
            raise SystemExit(2)
        # A command-line answer is never an owner channel.
        resolved_via = DeferredQuestion.ResolvedVia.AGENT if agent_surface else DeferredQuestion.ResolvedVia.LOCAL
        answered: list[int] = list(granted)
        skipped: list[int] = []
        for target in (pk for pk in targets if pk not in granted):
            try:
                with transaction.atomic():
                    row = DeferredQuestion.consume(target, answer=text)
                    if row is None:
                        skipped.append(target)
                        continue
                    row.resolved_via = resolved_via
                    row.save(update_fields=["resolved_via"])
                    DeferredQuestionAudit.objects.create(
                        question=row,
                        action="answered",
                        answer_text=text,
                        resolver_id=resolver_id,
                    )
                    answered.append(row.pk)
            except DeferredQuestionError as exc:
                self.stderr.write(str(exc))
                raise SystemExit(2) from exc
        if skipped:
            self.stderr.write(f"not found or already resolved: {', '.join(str(i) for i in skipped)}")
        if not answered:
            raise SystemExit(1)
        return f"answered {len(answered)}: {', '.join(f'#{pk}' for pk in answered)}."

    @command(name="answer-as-owner")
    def answer_as_owner(
        self,
        question_id: int,
        text: Annotated[str, typer.Argument(help="The answer the owner gave in their own session.")],
        *,
        also: Annotated[
            list[int] | None,
            typer.Option("--also", help="Another owner card this same answer resolves (repeatable)."),
        ] = None,
        owner_words: Annotated[
            str,
            typer.Option("--owner-words", help="The owner's own words, kept on the card when TEXT is a button label."),
        ] = "",
    ) -> str:
        """Answer pending owner cards the owner is answering in their own session, never from a dispatched agent.

        The card closes in Slack and the parked task resumes, as a tap does; ``answer`` still refuses owner cards.
        """
        text = text_or_stdin(text)
        if not text.strip():
            self.stderr.write("answer text must not be empty")
            raise SystemExit(2)
        if is_dispatched_agent_process():
            ids = {question_id, *(also or [])}
            cards = DeferredQuestion.objects.filter(pk__in=ids, audience=DeferredQuestion.Audience.ADMIN_QUESTION)
            granted = {
                card.pk
                for card in cards.order_by("pk")
                if card.is_pending and answer_with_grant(card, text, actor="answer-as-owner")
            }
            if granted != ids:
                self.stderr.write(f"a dispatched agent cannot answer an owner card; {OWNER_GRANT_ROUTE}.")
                raise SystemExit(2)
            for pk in granted:
                keep_owner_words(pk, owner_words)
            return f"answered {len(granted)}: {', '.join(f'#{pk}' for pk in sorted(granted))}."
        outcome = answer_cards_as_owner([question_id, *(also or [])], text, owner_words=owner_words)
        if outcome.already_answered:
            self.stderr.write(f"already answered: {', '.join(f'#{pk}' for pk in outcome.already_answered)}")
        if outcome.refused:
            self.stderr.write(f"not an owner card a typed answer can close: {', '.join(map(str, outcome.refused))}")
        if not outcome.answered:
            raise SystemExit(1)
        return f"answered {len(outcome.answered)}: {', '.join(f'#{pk}' for pk in outcome.answered)}."

    @command()
    def dismiss(
        self,
        question_ids: Annotated[
            list[int],
            typer.Argument(help="One or more question ids to dismiss with the same reason."),
        ],
        reason: Annotated[
            str,
            typer.Option("--reason", help="Why the question is being dropped (audit trail)."),
        ] = "no longer relevant",
        resolver_id: Annotated[
            str,
            typer.Option("--resolver", help="Identity of the resolver (audit trail)."),
        ] = "",
    ) -> str:
        """Dismiss pending questions without answering them; live owner limits require a direct owner command.

        Takes MANY ids because a backlog is dismissed by the class, not one at a
        time. A containerized invocation costs a round-trip of its own, so clearing
        a long queue one command each is slow.

        Each id is consumed in its OWN transaction, so an id that is already resolved
        skips instead of rolling back the ids around it — partial success is the
        normal outcome of a sweep, not a failure of one.
        """
        reason = text_or_stdin(reason)
        try:
            outcome = dismiss_each(
                question_ids,
                reason=reason.strip() or "no longer relevant",
                resolver_id=resolver_id,
                direct_owner=direct_owner_action(),
                dispatched=is_dispatched_agent_process(),
            )
        except DeferredQuestionError as exc:
            self.stderr.write(str(exc))
            raise SystemExit(2) from exc
        if outcome.skipped:
            self.stderr.write(f"not found or already resolved: {', '.join(str(i) for i in outcome.skipped)}")
        if outcome.refused:
            self.stderr.write(
                f"owner decision required: {', '.join(f'#{pk} ({kind})' for pk, kind in outcome.refused)}"
            )
        if not outcome.dismissed:
            raise SystemExit(2 if outcome.refused else 1)
        return f"dismissed {len(outcome.dismissed)}: {', '.join(f'#{pk}' for pk in outcome.dismissed)}."

    @command()
    def resurface(
        self,
        user_id: Annotated[
            str,
            typer.Option("--user-id", help="Slack user id to DM (defaults to the configured user)."),
        ] = "",
        overlay: Annotated[
            str,
            typer.Option("--overlay", help="Set T3_OVERLAY_NAME for the call (per-overlay bot routing)."),
        ] = "",
    ) -> str:
        """Re-post the pending backlog to the user's Slack DM (away→present drain).

        Manual / idempotent entry point to the same
        :func:`teatree.core.notify_question_drains.drain_deferred_questions` egress the
        ``write_override(MODE_PRESENT)`` away→present transition auto-fires,
        so a re-run never double-posts (the ``BotPing`` ledger dedupes).
        """
        delivered, total = drain_deferred_questions(user_id=user_id, overlay=overlay)
        if total == 0:
            return "no pending questions to resurface."
        if delivered == 0 and owner_quiet_now():
            return f"{NIGHT_HOLD}; {total} question(s) still pending."
        if delivered == 0:
            return (
                f"resurfaced nothing new — {total} question(s) still pending. Either none was newly "
                f"selected, or no attempted send landed; check the BotPing ledger for which."
            )
        # Name what is left, not just what went out: the number that matters to the
        # reader is the remainder.
        remaining = max(0, total - delivered)
        return f"resurfaced {delivered} new question(s); {remaining} of {total} still pending."
