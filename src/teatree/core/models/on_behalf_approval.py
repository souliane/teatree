"""Recorded per-post user-approval channel for the on-behalf pre-gate.

The posture pre-gate (``teatree.on_behalf_gate``)
refuses to publish a post made under the user's identity to a
colleague/customer surface (BLOCK verdict under a forbidding posture)
unless the user has approved it. Its only
satisfier must NOT be an interactive TTY — a chat-only operator plus any
unattended loop could then never let a sanctioned reply go out.

``OnBehalfApproval`` is the parallel of the already-validated ``DbApproval`` (which itself mirrors
``MergeClear`` / BLUEPRINT §17.4):

* guarded factory :meth:`OnBehalfApproval.record` is the only way a row is
    written;
* a maker/coding-agent/loop approver id is refused (~ the maker!=checker
    ``is_non_reviewer_role()`` guard) — the executing agent can never
    self-authorize the post it is about to make;
* ``consumed_at`` makes every approval single-use, per-post — no standing
    approval survives one post;
* ``target`` + ``action`` strictly scope the approval — it authorizes that
    one post (e.g. ``post_comment`` on ``org/repo#42``) and nothing else;
* :class:`OnBehalfAudit` (~ ``DbAudit`` / ``MergeAudit``) is the
    post-publication audit row: who approved, which target, which action,
    when.

A user satisfies the gate by recording one of these rows
(``t3 review approve-on-behalf <target> <action> --approver <id>``) — no
terminal required; the agent then publishes and the row is consumed. With
no recorded approval the gate does NOT post: it surfaces the blocked post
to the user (the user-notify path) so the user can approve in plain text.
"""

import re
from datetime import timedelta
from typing import ClassVar

from django.db import models, transaction
from django.utils import timezone

from teatree.core.models.live_post_approval import canonical_mr_scope
from teatree.core.models.operator_identity import PersonAttributedModel
from teatree.core.models.reviewer_identity import is_non_reviewer_role
from teatree.utils.forge import FORGE_HOSTS
from teatree.utils.url_slug import pr_ref_from_url

#: The source of an authorization an admin's own Slack message recorded; a typed one has none.
ORDER_SOURCE = "slack:"
#: What one admin order covers for as long as it stands: every post and reply on its merge request.
ORDER_COVERS_EVERY = frozenset({"post_comment", "reply_to_discussion"})
#: How long an admin's order stands; after it, a new order is needed.
ORDER_LIFETIME = timedelta(hours=24)


#: A GitHub pull request's consent names its forge; a bare ``<project>!<number>`` is a GitLab merge request's.
GITHUB_TARGET_PREFIX = "github:"
_MERGE_REQUEST_SCOPE = re.compile(r"[^\s!:]+![0-9]+")


def canonical_on_behalf_target(target: str, *, forge: str = "", action: str = "") -> str:
    """The one key an on-behalf approval is recorded, checked and spent under, whatever form names the target.

    A merge or pull request URL, or ``<repo>!<iid>``, becomes ``<repo>!<iid>``; a GitHub pull request's (its URL, a
    ``github:`` key, or *forge* ``github``) carries the ``github:`` prefix, so one path and number on the two forges
    are two consents. For approvals on another host, the exact web authority is also in the key. Any other target
    (an issue, a ``ticket:<pk>``, a Slack thread) is kept as given, stripped.
    """
    raw = target.strip()
    name = raw.removeprefix(GITHUB_TARGET_PREFIX)
    ref = pr_ref_from_url(name)
    scope = ref.short if ref is not None else name
    if not _MERGE_REQUEST_SCOPE.fullmatch(scope):
        return canonical_mr_scope(raw)
    github = (
        (ref.host_kind == "github") if ref is not None else (raw.startswith(GITHUB_TARGET_PREFIX) or forge == "github")
    )
    host_kind = "github" if github else "gitlab"
    if action.strip() in {"approve", "unapprove"} and ref and ref.authority and ref.authority != FORGE_HOSTS[host_kind]:
        return f"{host_kind}@{ref.authority}:{scope}"
    return f"{GITHUB_TARGET_PREFIX}{scope}" if github else scope


class OnBehalfApprovalError(ValueError):
    """An ``OnBehalfApproval`` was rejected at record time — the contract failed."""


class OnBehalfApprovalQuerySet(models.QuerySet["OnBehalfApproval"]):
    def live(self) -> "OnBehalfApprovalQuerySet":
        """The unconsumed rows, an admin's order only within its lifetime."""
        expired = models.Q(source__startswith=ORDER_SOURCE, created_at__lt=timezone.now() - ORDER_LIFETIME)
        return self.filter(consumed_at__isnull=True).exclude(expired)

    def for_action(self, target: str, action: str) -> "OnBehalfApprovalQuerySet":
        return self.live().filter(target=canonical_on_behalf_target(target, action=action), action=action.strip())


class OnBehalfApproval(models.Model):
    """One recorded user authorisation for exactly one target+action on-behalf post.

    Mirrors ``DbApproval`` / ``MergeClear`` (§17.4.2): a durable row,
    single-use (``consumed_at``), strictly scoped (``target`` + ``action``),
    creatable only through the guarded :meth:`record` factory which refuses
    a self/agent/loop approver. A consumed or scope-mismatched row is
    treated as absent by :meth:`matches`.
    """

    target = models.CharField(max_length=512)
    action = models.CharField(max_length=64)
    approver_id = models.CharField(max_length=255)
    #: The verified message that is this authorization, e.g. ``slack:<channel>:<ts>``; empty for a typed one.
    source = models.CharField(max_length=255, blank=True, default="", db_default="")
    created_at = models.DateTimeField(default=timezone.now)
    consumed_at = models.DateTimeField(null=True, blank=True)

    objects = OnBehalfApprovalQuerySet.as_manager()

    class Meta:
        db_table = "teatree_on_behalf_approval"
        ordering: ClassVar = ["-created_at"]

    def __str__(self) -> str:
        return f"on-behalf-approval<{self.action}:{self.target} by {self.approver_id}>"

    @classmethod
    def record(cls, target: str, action: str, approver_id: str, *, source: str = "") -> "OnBehalfApproval":
        """The single guarded factory for a recorded per-post approval.

        Enforces the contract before any row is written and raises
        :class:`OnBehalfApprovalError` with a precise reason on the first
        violation: non-empty ``target``/``action``/``approver_id``; an
        ``approver_id`` that is NOT a maker/coding-agent/loop role (the
        executing agent can never self-authorize the post — ≈ the
        maker≠checker ``is_non_reviewer_role()`` guard on
        ``MergeClear.issue`` / ``DbApproval.record``). Construction is
        atomic so a rejected approval leaves no partial row.
        """
        clean_target = canonical_on_behalf_target(target, action=action)
        if not clean_target:
            msg = "target is required and must be non-empty"
            raise OnBehalfApprovalError(msg)

        clean_action = action.strip()
        if not clean_action:
            msg = "action is required and must be non-empty"
            raise OnBehalfApprovalError(msg)

        approver = approver_id.strip()
        if not approver:
            msg = "approver_id is required and must be non-empty"
            raise OnBehalfApprovalError(msg)
        if is_non_reviewer_role(approver):
            msg = (
                f"approver_id {approver!r} is a maker/coding-agent/loop role — an "
                f"OnBehalfApproval must be recorded by a user, never self-authorized "
                f"by the executing agent (mirrors DbApproval / MergeClear §17.8)"
            )
            raise OnBehalfApprovalError(msg)

        with transaction.atomic():
            return cls.objects.create(
                target=clean_target, action=clean_action, approver_id=approver, source=source.strip()
            )

    @property
    def covers_every_post(self) -> bool:
        """An admin's order to post covers every post and reply on its merge request, so a post never spends it."""
        return self.source.startswith(ORDER_SOURCE) and self.action in ORDER_COVERS_EVERY

    @classmethod
    def revoke_orders(cls, approver_id: str) -> int:
        """Withdraw every standing order *approver_id* gave; returns how many were withdrawn."""
        rows = cls.objects.live().filter(approver_id=approver_id, source__startswith=ORDER_SOURCE)
        return rows.update(consumed_at=timezone.now())

    def matches(self, target: str, action: str) -> bool:
        """True iff this row is unconsumed and scoped to exactly *target* + *action*.

        A consumed approval is single-use and no longer matches (reusing it
        would let a replay slip a second unapproved post through). The scope
        is exact under canonicalization: an approval recorded for an MR in
        any surface form (URL or ``<repo>!<iid>``) matches a consume token
        for the SAME MR in any other form, but never a different MR or
        action (see :func:`canonical_on_behalf_target`).
        """
        if self.consumed_at is not None:
            return False
        return self.target == canonical_on_behalf_target(target, action=action) and self.action == action.strip()

    @classmethod
    def has_unconsumed(cls, target: str, action: str) -> bool:
        """True iff an unconsumed approval is recorded for exactly *target* + *action*.

        The read-only peek behind
        :func:`~teatree.core.on_behalf_gate_recorded.on_behalf_block_message`:
        it reports whether a consume *would* succeed without claiming the row,
        so a caller can refuse a blocked post early before doing expensive
        prep. It never stamps ``consumed_at`` — the actual single-use claim
        stays inside :meth:`consume`, run atomically with the post.
        """
        return cls.objects.for_action(target, action).exists()

    @classmethod
    def consume(cls, target: str, action: str) -> "OnBehalfApproval | None":
        """Atomically claim and consume the matching unconsumed approval, if any.

        Returns the consumed row (so the caller can write the audit) or
        ``None`` when no valid recorded approval exists for this exact
        target+action — the caller then surfaces the blocked post to the
        user instead of publishing. The ``consumed_at`` stamp +
        ``select_for_update`` make the claim single-use even under a
        concurrent second post on the same target+action.
        """
        with transaction.atomic():
            row = cls.objects.for_action(target, action).select_for_update().order_by("created_at", "pk").first()
            if row is None:
                return None
            if row.covers_every_post:
                return row
            row.consumed_at = timezone.now()
            row.save(update_fields=["consumed_at"])
            return row


class OnBehalfAudit(PersonAttributedModel):
    """Post-publication audit of a recorded-approval on-behalf post.

    ≈ ``DbAudit`` / ``MergeAudit`` (§17.4): who approved, which
    target, which action, when the post actually went out.
    """

    approval = models.ForeignKey(
        OnBehalfApproval,
        on_delete=models.CASCADE,
        related_name="audits",
    )
    target = models.CharField(max_length=512)
    action = models.CharField(max_length=64)
    approver_id = models.CharField(max_length=255)
    executed_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "teatree_on_behalf_audit"
        ordering: ClassVar = ["-executed_at"]

    def __str__(self) -> str:
        return f"on-behalf-audit<{self.action}:{self.target} by {self.approver_id}>"
