import re
from dataclasses import asdict
from datetime import timedelta
from typing import ClassVar

from django.db import models, transaction
from django.utils import timezone

from teatree.forge_writes.request import UNIDENTIFIED, WriteRequest, WrittenAs
from teatree.forge_writes.routes import MERGE
from teatree.utils.forge import NOTE_ANCHORS

_NOTE_ANCHOR = re.compile(rf"{NOTE_ANCHORS['gitlab']}(\d+)$")


class ForgeWriteManager(models.Manager["ForgeWrite"]):
    def reserve(
        self,
        request: WriteRequest,
        *,
        run_id: str,
        per_item_per_hour: int,
        per_day: int,
        identity: WrittenAs = UNIDENTIFIED,
    ) -> "ForgeWrite":
        """Count the write in the database before it is sent; the row it returns is REFUSED when a cap is passed."""
        now = timezone.now()
        with transaction.atomic():
            row = self.create(
                method=request.method,
                kind=request.kind,
                item_kind=request.item_kind,
                item_iid=request.item_iid,
                project_id=request.project_id,
                project_path=request.project_path,
                run_id=run_id,
                **asdict(identity),
            )
            today = self.exclude(status__in=ForgeWrite.UNCOUNTED).filter(created_at__gte=now - timedelta(days=1))
            if (
                request.item_iid is not None
                and self._of_item(today, request).filter(created_at__gte=now - timedelta(hours=1)).count()
                > per_item_per_hour
            ):
                row.refuse(
                    f"{per_item_per_hour} writes per item per hour is the cap, and {request.item_path} is past it"
                )
            elif today.count() > per_day:
                row.refuse(f"{per_day} writes per day is the cap, and the last day is past it")
        return row

    def record_refusal(
        self, request: WriteRequest, *, run_id: str, reason: str, identity: WrittenAs = UNIDENTIFIED
    ) -> "ForgeWrite":
        return self.create(
            method=request.method,
            kind=request.kind,
            item_kind=request.item_kind,
            item_iid=request.item_iid,
            project_id=request.project_id,
            project_path=request.project_path,
            run_id=run_id,
            status=ForgeWrite.Status.REFUSED,
            reason=reason,
            **asdict(identity),
        )

    def record_choice(self, identity: WrittenAs, *, project_path: str, run_id: str) -> "ForgeWrite":
        """A push has no request the factory sends; its row marks the moment its login was chosen."""
        return self.create(
            method="GIT",
            kind="git_push",
            project_path=project_path,
            run_id=run_id,
            status=ForgeWrite.Status.CHOSEN,
            **asdict(identity),
        )

    def merge_relayed(self, *, slug: str, pr_id: int, account: str) -> "ForgeWrite":
        """A merge the forge writer sends for this process, counted before it leaves; the writer logs it itself."""
        return self.create(
            method="PUT",
            kind=MERGE,
            item_kind="mr",
            item_iid=pr_id,
            project_path=slug,
            account=account,
            logged_at=timezone.now(),
        )

    def unlogged(self) -> "models.QuerySet[ForgeWrite]":
        settled = (ForgeWrite.Status.LANDED, ForgeWrite.Status.REFUSED)
        return self.filter(status__in=settled, logged_at__isnull=True).order_by("created_at")

    def landed_note_ids(self, *, project_path: str, merge_request_iid: int) -> frozenset[int]:
        urls = self.filter(
            project_path__iexact=project_path,
            item_kind="mr",
            item_iid=merge_request_iid,
            status=ForgeWrite.Status.LANDED,
            url__contains=NOTE_ANCHORS["gitlab"],
        ).values_list("url", flat=True)
        return frozenset(int(anchor[1]) for url in urls if (anchor := _NOTE_ANCHOR.search(url)))

    def merge_sent(self, *, slug: str, pr_id: int) -> bool:
        """Whether the factory may have merged the request; a merge the guard refused or the forge turned down did not.

        A merge write stays reserved while no answer to it is known, so a merge that went out unanswered counts.
        """
        sent = (ForgeWrite.Status.RESERVED, ForgeWrite.Status.LANDED)
        return self.filter(kind=MERGE, item_iid=pr_id, project_path__iexact=slug, status__in=sent).exists()

    def claim_log(self, row: "ForgeWrite") -> bool:
        return self.filter(pk=row.pk, logged_at__isnull=True).update(logged_at=timezone.now()) == 1

    def release_log(self, row: "ForgeWrite") -> None:
        self.filter(pk=row.pk).update(logged_at=None)

    @staticmethod
    def _of_item(writes: "models.QuerySet[ForgeWrite]", request: WriteRequest) -> "models.QuerySet[ForgeWrite]":
        project = (
            models.Q(project_id=request.project_id)
            if request.project_id is not None
            else models.Q(project_path__iexact=request.project_path)
        )
        return writes.filter(project, item_kind=request.item_kind, item_iid=request.item_iid)


class ForgeWrite(models.Model):
    """One write the factory made, or was refused, on the GitLab write path; the cap counts these rows."""

    class Status(models.TextChoices):
        RESERVED = "reserved"
        LANDED = "landed"
        FAILED = "failed"
        REFUSED = "refused"
        CHOSEN = "chosen"

    created_at = models.DateTimeField(default=timezone.now, db_index=True)
    method = models.CharField(max_length=8)
    kind = models.CharField(max_length=32)
    project_id = models.PositiveBigIntegerField(null=True, blank=True)
    project_path = models.CharField(max_length=512, blank=True, default="")
    item_kind = models.CharField(max_length=16, blank=True, default="")
    item_iid = models.PositiveIntegerField(null=True, blank=True)
    url = models.CharField(max_length=1024, blank=True, default="")
    run_id = models.CharField(max_length=255, blank=True, default="")
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.RESERVED)
    reason = models.TextField(blank=True, default="")
    identity_kind = models.CharField(max_length=32, blank=True, default="")
    account = models.CharField(max_length=255, blank=True, default="")
    rung = models.PositiveSmallIntegerField(null=True, blank=True)
    fingerprint = models.CharField(max_length=16, blank=True, default="")
    send_audit = models.OneToOneField(
        "core.SendAudit", on_delete=models.SET_NULL, null=True, blank=True, related_name="forge_write"
    )
    logged_at = models.DateTimeField(null=True, blank=True)

    UNCOUNTED: ClassVar = (Status.REFUSED, Status.CHOSEN)

    objects = ForgeWriteManager()

    class Meta:
        indexes: ClassVar = [models.Index(fields=["project_id", "item_kind", "item_iid", "created_at"])]

    def __str__(self) -> str:
        return f"{self.method} {self.kind} {self.project_id or self.project_path} {self.status}"

    def landed(self, *, project_id: int | None, project_path: str, url: str) -> None:
        self.status = self.Status.LANDED
        self.project_id = project_id or self.project_id
        self.project_path = project_path or self.project_path
        self.url = url
        self.save(update_fields=["status", "project_id", "project_path", "url"])

    def failed(self, reason: str) -> None:
        self.status = self.Status.FAILED
        self.reason = reason
        self.save(update_fields=["status", "reason"])

    def unanswered(self, reason: str) -> None:
        self.reason = reason
        self.save(update_fields=["reason"])

    def refuse(self, reason: str) -> None:
        self.status = self.Status.REFUSED
        self.reason = reason
        self.save(update_fields=["status", "reason"])
