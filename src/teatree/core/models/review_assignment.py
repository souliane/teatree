"""Durable review-intent record for the Slack reaction/mention auto-assign loop.

A Slack reaction or ``@``-mention on a message that references an MR/PR is the
trigger that brings the user onto that MR's reviewer list. This model is the
durable idempotent ledger row for that intent.

The ``(overlay, mr_url, user_id)`` key preserves one ask per person and target. A verified mention remains
pending for dispatch until the reviewer lane covers it. The review outcome has its own lifecycle.
"""

from dataclasses import dataclass
from typing import ClassVar

from django.db import models, transaction
from django.utils import timezone

from teatree.types import ts_seconds


@dataclass(frozen=True, slots=True)
class ReviewIntent:
    """Origin metadata for a :class:`ReviewAssignment` row.

    The ``(overlay, mr_url, user_id)`` triple is the idempotency key. The
    Slack ``channel``/``slack_ts`` plus ``trigger`` record what produced
    the intent so the audit trail can answer "was this a reaction or a
    mention?" and "which message in which channel?".
    """

    mr_url: str
    user_id: str
    channel: str
    slack_ts: str
    trigger: str
    overlay: str = ""
    verified_mention: bool = False


class ReviewAssignment(models.Model):
    """One user-intent-to-review record for a specific MR seen in Slack.

    The lifecycle is monotonic ``pending`` → ``approved`` (when the MR
    lands an approve transition). ``approved`` is reachable from any
    non-approved state. The claim reaction is not tied to discovery, so the
    scanner never posts a ``:eyes:`` claim at discovery time.
    """

    class State(models.TextChoices):
        PENDING = "pending"
        APPROVED = "approved"

    class Trigger(models.TextChoices):
        REACTION = "reaction"
        MENTION = "mention"
        #: Handed over by a review channel: a request like the forge's own, so the standing review rules still apply.
        ASSIGNED = "assigned"

    class MentionDispatch(models.TextChoices):
        PENDING = "pending"
        COVERED = "covered"

    overlay = models.CharField(max_length=64, blank=True, default="")
    mr_url = models.URLField(max_length=500)
    user_id = models.CharField(max_length=64)
    channel = models.CharField(max_length=64)
    slack_ts = models.CharField(max_length=64)
    state = models.CharField(max_length=16, choices=State.choices, default=State.PENDING)
    trigger = models.CharField(max_length=16, default="")
    mention_dispatch = models.CharField(max_length=8, choices=MentionDispatch.choices, blank=True, default="")
    observed_at = models.DateTimeField(default=timezone.now)
    approved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "teatree_review_assignment"
        ordering: ClassVar = ["observed_at"]
        constraints: ClassVar = [
            models.UniqueConstraint(
                fields=["overlay", "mr_url", "user_id"],
                name="uniq_reviewassignment_overlay_mr_user",
            ),
        ]

    def __str__(self) -> str:
        return f"review-assignment<{self.pk}:{self.state} {self.mr_url} user={self.user_id}>"

    @classmethod
    @transaction.atomic
    def record(cls, intent: ReviewIntent) -> "ReviewAssignment | None":
        """Insert one row idempotently on ``(overlay, mr_url, user_id)``; ``slack_ts`` is the message asking.

        A person's own ask replaces a hand-over. A later ask replaces an earlier one, and a verified mention
        supersedes a mention with no sender proof. A repeated observation leaves the row alone.
        """
        if not intent.mr_url or not intent.user_id:
            return None
        verified = intent.trigger == cls.Trigger.MENTION and intent.verified_mention
        row, created = cls.objects.select_for_update().get_or_create(
            overlay=intent.overlay,
            mr_url=intent.mr_url,
            user_id=intent.user_id,
            defaults={
                "channel": intent.channel,
                "slack_ts": intent.slack_ts,
                "trigger": intent.trigger,
                "mention_dispatch": cls.MentionDispatch.PENDING if verified else "",
            },
        )
        if created:
            return row
        if intent.trigger == cls.Trigger.ASSIGNED:
            return None
        if intent.trigger == cls.Trigger.MENTION and not verified and row.mention_dispatch:
            return None
        verifies_legacy = verified and row.trigger == cls.Trigger.MENTION and not row.mention_dispatch
        newer = ts_seconds(intent.slack_ts) > ts_seconds(row.slack_ts)
        if not (verifies_legacy or newer or row.trigger == cls.Trigger.ASSIGNED):
            return None
        row.trigger = intent.trigger
        row.channel = intent.channel
        row.slack_ts = intent.slack_ts
        pending = verified or row.mention_dispatch == cls.MentionDispatch.PENDING
        row.mention_dispatch = cls.MentionDispatch.PENDING if pending else ""
        row.save(update_fields=["trigger", "channel", "slack_ts", "mention_dispatch"])
        return row

    @classmethod
    def verified_ask(cls) -> models.Q:
        return models.Q(trigger=cls.Trigger.REACTION) | models.Q(
            trigger=cls.Trigger.MENTION, mention_dispatch__in=cls.MentionDispatch.values
        )

    @classmethod
    def cover_mention(cls, assignment_id: int, slack_ts: str) -> None:
        cls.objects.filter(pk=assignment_id, slack_ts=slack_ts, mention_dispatch=cls.MentionDispatch.PENDING).update(
            mention_dispatch=cls.MentionDispatch.COVERED
        )

    @classmethod
    def handed_over(cls, mr_url: str) -> bool:
        """Whether a review channel handed *mr_url* to the person: their own request, as a forge reviewer request is."""
        return cls.objects.filter(mr_url=mr_url, trigger=cls.Trigger.ASSIGNED).exists()

    def mark_approved(self) -> bool:
        """Mark this row as ``approved`` when the MR landed an approve transition."""
        updated = (
            type(self)
            .objects.filter(pk=self.pk)
            .exclude(state=self.State.APPROVED)
            .update(state=self.State.APPROVED, approved_at=timezone.now())
        )
        if updated:
            self.refresh_from_db(fields=["state", "approved_at"])
        return bool(updated)

    @classmethod
    def approve_for_mr(cls, *, mr_url: str, overlay: str = "") -> int:
        """Mark every row for *mr_url* as approved.

        Called from the ``PullRequest.approve`` post-transition signal to
        close the reaction-driven loop: reaction → review_intent
        dispatch → review → approve. The transition is idempotent — a
        re-fire on an already-approved row is a no-op. Returns the count
        of rows that transitioned for audit purposes; ``0`` when none
        were pending or the MR has no row.
        """
        if not mr_url:
            return 0
        transitioned = 0
        rows = cls.objects.filter(mr_url=mr_url, overlay=overlay).exclude(state=cls.State.APPROVED)
        for row in rows:
            if row.mark_approved():
                transitioned += 1
        return transitioned
