from typing import ClassVar

from django.db import models
from django.utils import timezone

from teatree.core.models.merge_clear import MergeClear
from teatree.core.models.operator_identity import PersonAttributedModel


class MergeAudit(PersonAttributedModel):
    """Post-merge audit record — the loop's independent flywheel signal (§17.4.4)."""

    clear = models.ForeignKey(
        MergeClear,
        on_delete=models.CASCADE,
        related_name="audits",
    )
    merged_sha = models.CharField(max_length=64)
    merged_at = models.DateTimeField(default=timezone.now)
    required_checks_status = models.CharField(max_length=32)
    forge_account = models.CharField(max_length=255, blank=True, default="")
    # The reconciled ``owner/repo`` the gate actually merged against,
    # stamped at merge time inside ``record_merge_and_advance``'s atomic block.
    # It is the merge-time truth the S1/S3 signal joins read FIRST — a
    # cross-repo merge is joined under its real repo, never the CLEAR's offline
    # workstream slug. Blank for older rows; the signal
    # resolver falls back to ``resolve_pr_repo_slug(clear)`` for those.
    repo_slug = models.CharField(max_length=255, blank=True, default="")
    # The expedite authoriser whose PENDING-checks waiver this merge actually used
    # (§17.4.3). Empty for every normal merge; non-empty only when the merge
    # proceeded on ``required_checks_status='pending'`` via the human-authorized
    # waiver — the durable audit trail of every expedited merge.
    expedited_by = models.CharField(max_length=255, blank=True, default="")
    # The standing substrate authorizer id this merge used.
    # Empty for every merge EXCEPT a substrate merge authorized by the owner's
    # standing substrate auto-merge grant (as opposed to a per-PR recorded
    # ``human_authorizer``). The durable audit trail that keeps a
    # standing-delegation merge distinguishable from a person's own
    # authorization (invariant 4 audit).
    standing_delegation_by = models.CharField(max_length=255, blank=True, default="")
    owner_grant = models.ForeignKey(
        "core.OwnerGrant", null=True, blank=True, on_delete=models.PROTECT, related_name="merge_audits"
    )

    class Meta:
        db_table = "teatree_merge_audit"
        ordering: ClassVar = ["-merged_at"]

    def __str__(self) -> str:
        return f"merge-audit<{self.clear.slug}#{self.clear.pr_id}@{self.merged_sha[:8]}>"
