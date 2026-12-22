import os
import re
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import cast

import pytest
from django.db import connection, transaction
from django.tasks import task_backends
from django.test import TransactionTestCase
from django.utils import timezone

from teatree.agents.docs_refresh_input import batch_for_task
from teatree.core.forge_url import loop_anchor_q
from teatree.core.models import Loop, Task, Ticket
from teatree.docs_refresh_batch import build_batch
from teatree.loop.scanners.docs_refresh import DocsRefreshScanner
from teatree.quality.docs_history import stale_pages
from teatree.quality.docs_map import MAP_PATH, load_map
from tests._docs_refresh import make_mapped_repository
from tests._git_repo import run_git as git
from tests._refused_write import refused_write


@pytest.fixture
def repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for key in tuple(os.environ):
        if key.startswith("GIT_"):
            monkeypatch.delenv(key)
    return make_mapped_repository(tmp_path)


@dataclass
class Forge:
    rows: list[dict[str, object]] = field(default_factory=list)
    fail: bool = False
    calls: int = 0

    def current_user(self) -> str:
        return "example"

    def list_my_prs(self, author: str, *, updated_after: str | None = None) -> list[dict[str, object]]:
        self.calls += 1
        if self.fail:
            message = "forge unavailable"
            raise OSError(message)
        return self.rows


class TestDocsRefreshScanner(TransactionTestCase):
    @pytest.fixture(autouse=True)
    def _fixture_repository(self, repository: Path, tmp_path: Path) -> None:
        self.repository = repository
        self.empty = tmp_path / "absent-map"
        self.empty.mkdir()

    def test_shipped_map_queues_only_writable_documentation_pages(self) -> None:
        root = self.repository
        shipped_map = Path(__file__).resolve().parents[3] / MAP_PATH
        (root / MAP_PATH).write_text(shipped_map.read_text(encoding="utf-8"), encoding="utf-8")
        for page in load_map(root).pages:
            (root / page.path).parent.mkdir(parents=True, exist_ok=True)
            (root / page.path).touch()
        scanner = DocsRefreshScanner(root=root, overlay_name="shipped-map", host=Forge())
        stale = stale_pages(root)
        assert any(row.page.path == "docs/BLUEPRINT.md" for row in stale)
        signals = scanner.scan()
        task = Task.objects.get(ticket__overlay="shipped-map", phase="docs_refresh")
        batch = batch_for_task(task, root=root)
        selected = [page["path"] for page in batch["pages"]]
        assert 1 <= len(selected) <= 5
        assert all(path.startswith("docs/") and not path.startswith("docs/generated/") for path in selected)
        assert signals[0].payload["task_id"] == task.pk

    def test_scan_persists_input_before_task_and_deduplicates(self) -> None:
        scanner = DocsRefreshScanner(root=self.repository, overlay_name="example", host=Forge())
        signals = scanner.scan()
        task = Task.objects.get(phase="docs_refresh")
        batch = batch_for_task(task, root=self.repository)
        assert len(batch["pages"]) == 5
        assert task.ticket.extra["docs_refresh_batch"] == batch
        assert signals[0].kind in {"docs_refresh.queued", "docs_refresh.held"}
        scanner.scan()
        assert Task.objects.filter(phase="docs_refresh").count() == 1
        Task.objects.filter(pk=task.pk).update(status=Task.Status.CLAIMED)
        scanner.scan()
        assert Task.objects.filter(phase="docs_refresh").count() == 1

    def test_a_wait_defers_the_documentation_batch_until_release(self) -> None:
        scanner = DocsRefreshScanner(root=self.repository, overlay_name="example", host=Forge())
        batch = build_batch(self.repository, stale_pages(self.repository))
        ticket = Ticket.objects.create(issue_url=f"docs-refresh://example/{batch['batch_id']}", overlay="example")
        until = timezone.now() + timedelta(hours=1)
        ticket.record_wait("Waiting for the document owner", until=until, set_by="example")

        (signal,) = scanner.scan()

        assert signal.kind == "docs_refresh.held"
        assert "Waiting for the document owner" in signal.summary
        assert not Task.objects.filter(ticket=ticket).exists()
        assert not ticket.sessions.exists()
        ticket.refresh_from_db()
        assert "docs_refresh_batch" not in ticket.extra

        assert ticket.release_wait(set_before=until)
        scanner.scan()
        assert batch_for_task(Task.objects.get(ticket=ticket), root=self.repository) == batch

    def test_an_absent_map_is_a_named_hold_not_nothing_due(self) -> None:
        forge = Forge()
        signals = DocsRefreshScanner(root=self.empty, overlay_name="example", host=forge).scan()
        assert [signal.kind for signal in signals] == ["docs_refresh.held"]
        assert "documentation map is absent" in signals[0].summary
        assert forge.calls == 0
        assert not Task.objects.filter(phase="docs_refresh").exists()

    def test_only_protected_pages_cost_no_forge_read_or_task(self) -> None:
        mapping = self.repository / "docs/docs-map.toml"
        mapping.write_text(mapping.read_text().replace('path = "docs/p', 'path = "ROOT-P'))
        forge = Forge()
        assert DocsRefreshScanner(root=self.repository, overlay_name="example", host=forge).scan() == []
        assert forge.calls == 0
        assert not Task.objects.filter(phase="docs_refresh").exists()

    def test_open_refresh_pr_and_unreadable_forge_hold(self) -> None:
        forge = Forge(rows=[{"headRefName": "docs-refresh/older-batch"}])
        scanner = DocsRefreshScanner(root=self.repository, overlay_name="example", host=forge)
        assert scanner.scan()[0].kind == "docs_refresh.held"
        assert not Task.objects.filter(phase="docs_refresh").exists()
        forge.rows.clear()
        forge.fail = True
        assert "forge" in scanner.scan()[0].summary
        assert not Task.objects.filter(phase="docs_refresh").exists()

    def test_a_malformed_forge_row_is_a_named_hold(self) -> None:
        forge = Forge(rows=cast("list[dict[str, object]]", [None]))
        signals = DocsRefreshScanner(root=self.repository, overlay_name="example", host=forge).scan()
        assert signals[0].kind == "docs_refresh.held"
        assert "unreadable PR row" in signals[0].summary
        assert not Task.objects.filter(phase="docs_refresh").exists()

    def test_fresh_map_costs_no_forge_read_or_task(self) -> None:
        path = self.repository / "docs/docs-map.toml"
        text = path.read_text()
        path.write_text(
            re.sub(
                r'reviewed_at = "[0-9a-f]{40}"', f'reviewed_at = "{git(self.repository, "rev-parse", "HEAD")}"', text
            )
        )
        forge = Forge()
        assert DocsRefreshScanner(root=self.repository, overlay_name="example", host=forge).scan() == []
        assert forge.calls == 0
        assert not Task.objects.filter(phase="docs_refresh").exists()

    def test_shallow_history_is_a_named_hold(self) -> None:
        (self.repository / ".git/shallow").write_text(git(self.repository, "rev-parse", "HEAD") + "\n")
        forge = Forge()
        signals = DocsRefreshScanner(root=self.repository, overlay_name="example", host=forge).scan()
        assert "history is unknown" in signals[0].summary
        assert forge.calls == 0
        assert not Task.objects.filter(phase="docs_refresh").exists()

    def test_missing_overlay_holds_before_forge_or_ticket_creation(self) -> None:
        forge = Forge()
        signals = DocsRefreshScanner(root=self.repository, overlay_name="", host=forge).scan()
        assert signals[0].kind == "docs_refresh.held"
        assert "overlay anchor" in signals[0].summary
        assert forge.calls == 0
        assert not Ticket.objects.filter(issue_url__startswith="docs-refresh://").exists()

    def test_unavailable_schema_is_a_named_retryable_hold(self) -> None:
        scanner = DocsRefreshScanner(root=self.repository, overlay_name="example", host=Forge())
        # A session's own table of that name hides the real one, as a schema without the task columns would.
        with connection.cursor() as cursor:
            cursor.execute("CREATE TEMP TABLE teatree_task ()")
        try:
            signal = scanner.scan()[0]
            assert signal.kind == "docs_refresh.held"
            assert "database schema or connection is unavailable: ProgrammingError" in signal.summary
            assert signal.payload["retry"] is True
        finally:
            with connection.cursor() as cursor:
                cursor.execute("DROP TABLE pg_temp.teatree_task")
        assert not Task.objects.filter(phase="docs_refresh").exists()
        scanner.scan()
        assert Task.objects.filter(phase="docs_refresh").count() == 1

    def test_review_stamp_outside_main_history_holds_before_forge(self) -> None:
        mapping = self.repository / "docs/docs-map.toml"
        mapping.write_text(
            re.sub(r'reviewed_at = "[0-9a-f]{40}"', 'reviewed_at = "' + "0" * 40 + '"', mapping.read_text())
        )
        forge = Forge()
        signal = DocsRefreshScanner(root=self.repository, overlay_name="example", host=forge).scan()[0]
        assert "history is unknown" in signal.summary
        assert "review base is not a main ancestor" in signal.summary
        assert forge.calls == 0
        assert not Task.objects.filter(phase="docs_refresh").exists()

    def test_an_existing_frozen_input_cannot_be_replaced(self) -> None:
        batch = build_batch(self.repository, stale_pages(self.repository))
        prior = {**batch, "main_sha": "0" * 40}
        ticket = Ticket.objects.create(
            issue_url=f"docs-refresh://example/{batch['batch_id']}",
            overlay="example",
            extra={"docs_refresh_batch": prior},
        )
        signal = DocsRefreshScanner(root=self.repository, overlay_name="example", host=Forge()).scan()[0]
        assert "existing documentation batch differs from frozen input" in signal.summary
        ticket.refresh_from_db()
        assert ticket.extra["docs_refresh_batch"] == prior
        assert not Task.objects.filter(ticket=ticket).exists()

    def test_an_existing_foreign_ticket_cannot_be_claimed(self) -> None:
        batch = build_batch(self.repository, stale_pages(self.repository))
        ticket = Ticket.objects.create(issue_url=f"docs-refresh://example/{batch['batch_id']}", overlay="foreign")
        signal = DocsRefreshScanner(root=self.repository, overlay_name="example", host=Forge()).scan()[0]
        assert "documentation batch belongs to another overlay" in signal.summary
        ticket.refresh_from_db()
        assert ticket.overlay == "foreign"
        assert "docs_refresh_batch" not in ticket.extra
        assert not Task.objects.filter(ticket=ticket).exists()

    def test_atomic_queue_rechecks_a_competing_task_for_the_same_batch(self) -> None:
        scanner = DocsRefreshScanner(root=self.repository, overlay_name="example", host=Forge())
        batch = build_batch(self.repository, stale_pages(self.repository))
        first = scanner._queue(batch)
        second = scanner._queue(batch)
        assert second.pk == first.pk
        assert first.ticket.short_description == f"Loop anchor: docs refresh (example/{batch['batch_id']})"
        assert Ticket.objects.exclude(loop_anchor_q("issue_url")).filter(pk=first.ticket.pk).exists()
        assert Task.objects.filter(ticket=first.ticket, phase="docs_refresh").count() == 1
        assert batch_for_task(second, root=self.repository) == batch

    def test_ticket_persistence_failure_rolls_back_and_retry_recovers_same_batch(self) -> None:
        self._refused_write("teatree_ticket", "UPDATE OF extra", "NEW.extra ? 'docs_refresh_batch'")

    def test_task_creation_failure_rolls_back_and_retry_recovers_same_batch(self) -> None:
        self._refused_write("teatree_task", "INSERT", "NEW.phase = 'docs_refresh'")

    def _refused_write(self, table: str, event: str, condition: str) -> None:
        scanner = DocsRefreshScanner(root=self.repository, overlay_name="example", host=Forge())
        expected = build_batch(self.repository, stale_pages(self.repository))
        with refused_write(table, event, when=condition):
            signals = scanner.scan()
            assert signals[0].kind == "docs_refresh.held"
            assert not Task.objects.filter(phase="docs_refresh").exists()
            assert not Ticket.objects.filter(
                issue_url__startswith="docs-refresh://", extra__has_key="docs_refresh_batch"
            ).exists()
        scanner.scan()
        task = Task.objects.get(phase="docs_refresh")
        assert batch_for_task(task, root=self.repository) == expected

    def test_closed_unmerged_refresh_can_be_retried(self) -> None:
        forge = Forge()
        scanner = DocsRefreshScanner(root=self.repository, overlay_name="example", host=forge)
        scanner.scan()
        first = Task.objects.get(phase="docs_refresh")
        frozen = batch_for_task(first, root=self.repository)
        Task.objects.filter(pk=first.pk).update(status=Task.Status.COMPLETED)
        forge.rows.append({"source_branch": "docs-refresh/" + frozen["batch_id"]})
        assert scanner.scan()[0].kind == "docs_refresh.held"
        forge.rows.clear()
        scanner.scan()
        second = Task.objects.filter(phase="docs_refresh").latest("pk")
        assert second.pk != first.pk
        assert batch_for_task(second, root=self.repository) == frozen

    def test_batch_survives_later_main_changes_while_open_pr_holds(self) -> None:
        forge = Forge()
        scanner = DocsRefreshScanner(root=self.repository, overlay_name="example", host=forge)
        scanner.scan()
        first = Task.objects.get(phase="docs_refresh")
        frozen = batch_for_task(first, root=self.repository)
        Task.objects.filter(pk=first.pk).update(status=Task.Status.COMPLETED)
        forge.rows.append({"headRefName": "docs-refresh/" + frozen["batch_id"]})
        (self.repository / "src/p0.py").write_text("value = 2\n")
        git(self.repository, "add", "--", "src/p0.py")
        git(self.repository, "commit", "-m", "Further source change")
        git(self.repository, "update-ref", "refs/remotes/origin/main", "HEAD")
        assert scanner.scan()[0].kind == "docs_refresh.held"
        assert Task.objects.filter(phase="docs_refresh").count() == 1
        first.ticket.refresh_from_db()
        assert batch_for_task(first, root=self.repository) == frozen

    def test_admission_waits_for_outer_transaction_commit(self) -> None:
        Loop.objects.update_or_create(
            name="dispatch", defaults={"enabled": True, "script": "dispatch", "delay_seconds": 60}
        )
        backend = task_backends["default"]
        results = backend.results
        results.clear()
        scanner = DocsRefreshScanner(root=self.repository, overlay_name="t3-teatree", host=Forge())
        with transaction.atomic():
            scanner.scan()
            task = Task.objects.get(phase="docs_refresh")
            assert task.admitted_at is None
            assert results == []
            frozen = batch_for_task(task, root=self.repository)
        task.refresh_from_db()
        assert task.admitted_at is not None
        queued = [row for row in results if tuple(row.args) == (task.pk, "docs_refresh")]
        assert len(queued) == 1, [(row.args, row.task.name) for row in results]
        assert batch_for_task(task, root=self.repository) == frozen

    def test_admitted_task_emits_queued_signal_then_owns_the_next_scan(self) -> None:
        Loop.objects.update_or_create(
            name="dispatch", defaults={"enabled": True, "script": "dispatch", "delay_seconds": 60}
        )
        scanner = DocsRefreshScanner(root=self.repository, overlay_name="t3-teatree", host=Forge())
        signal = scanner.scan()[0]
        task = Task.objects.get(phase="docs_refresh")
        assert task.admitted_at is not None
        assert signal.kind == "docs_refresh.queued"
        assert signal.payload["task_id"] == task.pk
        assert signal.payload["batch_id"] == batch_for_task(task, root=self.repository)["batch_id"]
        assert scanner.scan() == []
        assert Task.objects.filter(phase="docs_refresh").count() == 1
