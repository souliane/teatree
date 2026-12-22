"""The IMPLEMENT phase — synthetic mechanism ticket + normal maker pipeline.

An ADMITTED directive whose sketch is a ``setting_policy_gate`` anchors an ``AUTHOR``
``Ticket`` on a unique synthetic issue URL and rides :meth:`Ticket.schedule_implementing`
— planning first, then the SAME isolated-worktree → plan gate → design/quality critic → cold review →
critic-gated merge keystone every ticket uses. The self-modification code is held
to the clean bar by those gates for free; the directive loop gains ZERO new merge
authority. ``extra["directive_id"]`` links the ticket back so the directive-scoped
plan gates (``mechanism_placement``) key on it.

The admission baseline is snapshotted here so VERIFYING's no-collateral-regression evidence has a reference.
"""

from teatree.core.forge_url import directive_impl_anchor
from teatree.core.models import Directive, FactoryScoreSnapshot
from teatree.core.models.acting_admin import acting_admin_for
from teatree.core.models.task import Task
from teatree.core.models.ticket import Ticket
from teatree.core.models.ticket_start_record import StartSource, approve_start_once
from teatree.loops.shared.score import read_score

_DIRECTIVE_KEY = "directive_id"

#: The synthetic mechanism ticket's short-description cap.
_BRIEF_LEN = 80


def implementation_brief(directive: Directive) -> str:
    """The implementer's brief — built ONLY from the ratified, sanitized fields.

    The implementer-never-refetches guarantee: the brief is the ``constraint_statement``
    (the ratified constraint) or, absent that, ``raw_text``. The ambient raw-mint
    path is disabled: the scanner never puts ``source_event.body`` on a ``Directive``. Reading
    ``directive.source_event`` here would reintroduce the trifecta; this function
    deliberately never does.
    """
    return (directive.constraint_statement or directive.raw_text).strip()[:_BRIEF_LEN]


def _baseline_snapshot(directive: Directive) -> FactoryScoreSnapshot:
    """Record the admission-baseline factory score for the directive's scope."""
    overlay = directive.scope_overlay
    return FactoryScoreSnapshot.objects.record_snapshot(read_score(overlay=overlay), overlay=overlay)


def schedule_directive_implementation(directive: Directive) -> Task | None:
    """Anchor the directive's synthetic mechanism ticket + schedule its implementation, planned first.

    Idempotent per directive (the synthetic issue URL dedups); snapshots the
    admission baseline and transitions the directive ``ADMITTED`` → ``IMPLEMENTING``.
    Returns the scheduled ``Task`` (``None`` once the ticket has left NOT_STARTED or
    already carries a coding task).
    """
    issue_url = directive_impl_anchor(directive.pk)
    short = implementation_brief(directive)
    ticket, _ = Ticket.objects.get_or_create(
        issue_url=issue_url,
        defaults={
            "role": Ticket.Role.AUTHOR,
            "short_description": short,
            "overlay": lambda: Ticket.creation_overlay(directive.scope_overlay),
        },
    )
    ticket.merge_extra(set_keys={_DIRECTIVE_KEY: directive.pk})
    ratified_by = acting_admin_for(directive.ratify_question) if directive.ratify_question is not None else ""
    approve_start_once(ticket, by=ratified_by or "admin", source=StartSource.RATIFY_CARD)
    task: Task | None = None
    already_scheduled = Task.objects.pending_in_phase("coding").filter(ticket=ticket).exists()
    if not already_scheduled and ticket.state == Ticket.State.NOT_STARTED:
        task = ticket.schedule_implementing("coding", reason=f"Directive {directive.pk} mechanism — {short}")
    directive.begin_implementation(ticket, baseline_snapshot=_baseline_snapshot(directive))
    return task


def skip_directive_implementation(directive: Directive) -> None:
    """The ``activation_only`` path: snapshot the baseline + skip straight to CONFIGURING.

    A directive whose interpreter found the generic mechanism already exists has no
    code to build, so there is no synthetic ticket — only the admission baseline and
    the ``ADMITTED`` → ``CONFIGURING`` transition.
    """
    directive.skip_to_configuring(baseline_snapshot=_baseline_snapshot(directive))
