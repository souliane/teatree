"""A ticket's folder goes with its last checkout: its ``.t3-cache`` and the folder, never what a checkout holds."""

from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.config import worktree_root
from teatree.core.cleanup.ticket_dirs import remove_finished
from teatree.core.evidence.capture_receipts import POSTED_CAPTURES, CaptureVersion
from teatree.core.models import Ticket, Worktree

OVERLAY = "t3-teatree"


class TestAFinishedTicketsFolder(TestCase):
    @pytest.fixture(autouse=True)
    def _ticket_dir(self) -> None:
        self.root = worktree_root(overlay=OVERLAY)
        self.ticket_dir = self.root / "1234-fix-disk"
        self.cache = self.ticket_dir / ".t3-cache"
        (self.cache / "artifacts").mkdir(parents=True)
        (self.cache / "artifacts" / "trace.zip").write_bytes(b"x" * 1024)
        (self.cache / "backend").mkdir()
        (self.cache / "backend" / ".t3-env.cache").write_text("A=1\n", encoding="utf-8")
        (self.ticket_dir / "frontend").mkdir()

    def _removed(self, ticket_dir: Path | None = None) -> bool:
        return remove_finished((ticket_dir or self.ticket_dir) / "backend", overlay=OVERLAY)

    def test_an_unposted_capture_survives_the_last_checkout(self) -> None:
        assert not self._removed()
        assert (self.cache / "artifacts" / "trace.zip").read_bytes() == b"x" * 1024

    def test_a_replacement_arriving_during_removal_keeps_its_bytes(self) -> None:
        trace = self.cache / "artifacts" / "trace.zip"
        incoming = self.root / "incoming.zip"
        incoming.write_bytes(b"a different capture")
        receipt = CaptureVersion.read(trace)
        assert receipt is not None
        ticket = Ticket.objects.create(
            overlay=OVERLAY,
            issue_url="https://example.test/issues/1234",
            extra={POSTED_CAPTURES: {"https://example.test/issues/1234#note_1": [receipt.key]}},
        )

        def replacing(operation: Callable) -> Callable:
            def at_removal(source: Path, *args, **kwargs):
                if source == trace and incoming.exists():
                    incoming.replace(trace)
                return operation(source, *args, **kwargs)

            return at_removal

        with patch.object(Path, "unlink", replacing(Path.unlink)), patch.object(Path, "rename", replacing(Path.rename)):
            removed = remove_finished(self.ticket_dir / "backend", overlay=OVERLAY, ticket_id=ticket.pk)

        assert not incoming.exists()
        assert not removed
        assert trace.read_bytes() == b"a different capture"

    def test_its_regenerable_cache_goes_when_no_captures_remain(self) -> None:
        (self.cache / "artifacts" / "trace.zip").unlink()
        (self.cache / "artifacts" / "run-no-evidence" / "empty").mkdir(parents=True)
        assert self._removed()
        assert not self.ticket_dir.exists()
        assert self.root.is_dir()

    def test_a_checkout_still_in_the_folder_keeps_its_cache_and_the_folder(self) -> None:
        (self.ticket_dir / "frontend" / "app.ts").write_text("work\n", encoding="utf-8")

        assert not self._removed()
        assert (self.cache / "artifacts" / "trace.zip").exists()

    def test_a_row_still_pointing_into_the_folder_keeps_it(self) -> None:
        ticket = Ticket.objects.create(overlay=OVERLAY, issue_url="https://example.test/issues/1234")
        Worktree.objects.create(
            ticket=ticket,
            overlay=OVERLAY,
            repo_path="frontend",
            branch="1234-fix-disk",
            extra={"worktree_path": str(self.ticket_dir / "frontend")},
        )

        assert not self._removed()
        assert self.cache.is_dir()

    def test_a_folder_outside_the_overlays_worktree_root_is_never_touched(self) -> None:
        nested = self.root / "group" / "1234-fix-disk"
        nested.parent.mkdir()
        self.ticket_dir.rename(nested)

        assert not self._removed(nested)
        assert (nested / ".t3-cache" / "artifacts" / "trace.zip").exists()

    def test_a_cache_that_is_a_link_is_left_with_what_it_points_at(self) -> None:
        elsewhere = self.root.parent / "elsewhere"
        self.cache.rename(elsewhere)
        self.cache.symlink_to(elsewhere)

        assert not self._removed()
        assert (elsewhere / "artifacts" / "trace.zip").exists()
        assert self.cache.is_symlink()

    def test_a_folder_already_gone_is_no_error(self) -> None:
        assert not self._removed(self.root / "never-provisioned")
