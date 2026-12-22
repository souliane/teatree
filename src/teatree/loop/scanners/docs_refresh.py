from dataclasses import dataclass
from pathlib import Path

import httpx
from django.db import DatabaseError, OperationalError, ProgrammingError, transaction

from teatree.auto_tickets import AutoSource, can_auto_create
from teatree.core.factory.phase_task_mint import mint_task
from teatree.core.forge_url import loop_anchor_description
from teatree.core.models import Session, Task, Ticket
from teatree.core.models.types import validated_ticket_extra
from teatree.core.task_dispatch import pending_admission_reason
from teatree.core.worktree.docs_refresh_scope import RefreshForge, refresh_pr_hold
from teatree.docs_refresh_batch import DocsRefreshBatch, build_batch
from teatree.loop.scanners.base import ScanSignal
from teatree.quality.docs_history import HistoryUnknownError, StalePage, stale_pages
from teatree.quality.docs_map import MAP_PATH
from teatree.quality.docs_scope import DOCS_REFRESH_BRANCH_PREFIX, writable_refresh_page
from teatree.utils.run import CommandFailedError, TimeoutExpired


@dataclass(slots=True)
class DocsRefreshScanner:
    root: Path
    overlay_name: str
    host: RefreshForge | None
    skill: str = "writing-docs"
    max_pages: int = 5
    name: str = "docs_refresh"

    def scan(self) -> list[ScanSignal]:
        if not can_auto_create(AutoSource.DOCS_REFRESH):
            return []
        if not (self.root / MAP_PATH).is_file():
            return self._hold("documentation map is absent")
        try:
            return self._scan_mapped()
        except HistoryUnknownError as exc:
            return self._hold(f"history is unknown: {exc}")
        except (OperationalError, ProgrammingError) as exc:
            return self._hold(f"database schema or connection is unavailable: {type(exc).__name__}")
        except (
            DatabaseError,
            OSError,
            RuntimeError,
            TypeError,
            ValueError,
            httpx.HTTPError,
            CommandFailedError,
            TimeoutExpired,
        ) as exc:
            return self._hold(f"refresh could not be prepared: {type(exc).__name__}: {exc}")

    def _scan_mapped(self) -> list[ScanSignal]:
        stale = self._stale_pages()
        if not stale:
            return []
        if not self.overlay_name:
            return self._hold("overlay anchor is unavailable")
        waiting = Task.objects.in_flight_for_phase(self.overlay_name, "docs_refresh").first()
        if waiting is not None:
            reason = (
                (pending_admission_reason("docs_refresh") or "task waiting for admission")
                if waiting.admitted_at is None
                else None
            )
            return self._hold(reason, task_id=waiting.pk) if reason else []
        if held := refresh_pr_hold(self.host):
            return self._hold(held)
        batch = build_batch(self.root, stale, max_pages=self.max_pages)
        task = self._queue(batch)
        task.refresh_from_db(fields=["admitted_at"])
        reason = (
            (pending_admission_reason("docs_refresh") or "task waiting for admission")
            if task.admitted_at is None
            else None
        )
        if reason:
            return self._hold(reason, task_id=task.pk)
        return [
            ScanSignal(
                kind="docs_refresh.queued",
                summary=f"documentation refresh queued for {self.overlay_name}",
                payload={
                    "overlay": self.overlay_name,
                    "phase": "docs_refresh",
                    "task_id": task.pk,
                    "batch_id": batch["batch_id"],
                    "skill": self.skill,
                },
            )
        ]

    def _stale_pages(self) -> list[StalePage]:
        stale = [row for row in stale_pages(self.root) if writable_refresh_page(row.page.path)]
        if any(row.reason == "review base is not a main ancestor" for row in stale):
            message = "a mapped review base is not a main ancestor"
            raise HistoryUnknownError(message)
        return stale

    def _queue(self, batch: DocsRefreshBatch) -> Task:
        issue_url = f"docs-refresh://{self.overlay_name}/{batch['batch_id']}"
        ticket, _created = Ticket.objects.get_or_create(
            issue_url=issue_url,
            defaults={
                "overlay": self.overlay_name,
                "repos": [batch["repository"].rsplit("/", 1)[-1]],
                "short_description": loop_anchor_description(issue_url),
            },
        )
        with transaction.atomic():
            ticket = Ticket.objects.select_for_update().get(pk=ticket.pk)
            extra = validated_ticket_extra(ticket.extra)
            prior = extra.get("docs_refresh_batch")
            if prior is not None and prior != batch:
                message = "existing documentation batch differs from frozen input"
                raise ValueError(message)
            if ticket.overlay != self.overlay_name:
                message = "documentation batch belongs to another overlay"
                raise ValueError(message)
            if prior is None:
                extra["docs_refresh_batch"] = batch
                extra["branch"] = DOCS_REFRESH_BRANCH_PREFIX + batch["batch_id"]
                ticket.extra = extra
                ticket.save(update_fields=["extra"])
            candidate = Task(
                ticket=ticket,
                phase="docs_refresh",
                subject="Refresh stale documentation",
                execution_reason=f"Refresh selected documentation through {self.skill}; batch {batch['batch_id']}",
            )
            return mint_task(
                candidate, open_session=lambda: Session.objects.create(ticket=ticket, agent_id="docs-refresh")
            ).task

    def _hold(self, reason: str, *, task_id: int | None = None) -> list[ScanSignal]:
        return [
            ScanSignal(
                kind="docs_refresh.held",
                summary=f"documentation refresh held: {reason}",
                payload={"overlay": self.overlay_name, "reason": reason, "retry": True, "task_id": task_id},
            )
        ]
