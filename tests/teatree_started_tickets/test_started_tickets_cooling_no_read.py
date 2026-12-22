import datetime as dt
from pathlib import Path
from unittest.mock import patch

import pytest
from django.utils import timezone
from django_tasks_db.models import DBTaskResult

from teatree.cleanup_proof import live_remote
from teatree.core.models import Ticket
from teatree.started_tickets import push_job
from teatree.started_tickets.stranded import Checkout
from teatree.started_tickets.verdict import Context, Kind, classify
from tests._stranded_fixtures import BRANCH, Slot, stranded


class TestStartedTicketsCoolingNoRead:
    @pytest.mark.django_db
    @pytest.mark.parametrize("state", ["current", "moved", "unreadable", "uncovered", "empty", "expired"])
    def test_cooling_skips_remote_reads_only_for_readable_covered_heads(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str
    ) -> None:
        monkeypatch.setenv("T3_DATA_DIR", str(tmp_path / "data"))
        slot = Slot.build(tmp_path)
        ticket = stranded(slot, 586, Ticket.State.CODED)
        request = push_job.Request(path=str(slot.path), branch=BRANCH, sha=slot.local_head)
        job_id = push_job.queue(ticket.pk, [request])
        recorded = push_job.Push(**request, landed=False, pushed_sha="", detail="push refused", notes="")
        if state == "uncovered":
            recorded["sha"] = "f" * 40
        age = dt.timedelta(hours=1) if state == "expired" else dt.timedelta(minutes=1)
        DBTaskResult.objects.filter(pk=job_id).update(
            status="SUCCESSFUL",
            finished_at=timezone.now() - age,
            return_value={"pushes": [] if state == "empty" else [recorded]},
        )
        push_job.mark_acted_on(ticket, job_id)
        ticket.refresh_from_db()
        candidates = [Checkout(slot.path, BRANCH)]
        if state == "moved":
            slot.commit("new-work.txt")
        elif state == "unreadable":
            candidates.append(Checkout(slot.path, "missing"))
        ctx = Context(now=timezone.now(), drainable={ticket.pk: candidates})

        with patch.object(live_remote, "run_with_status", wraps=live_remote.run_with_status) as runs:
            verdict = classify(ticket, ctx)

        assert verdict is not None
        assert verdict.kind == (Kind.WAITING if state in {"current", "unreadable", "empty"} else Kind.STRANDED)
        if state == "current":
            assert runs.call_count == 0
            assert f"{BRANCH} (head {slot.local_head[:8]})" in verdict.reason
            assert "was refused at" in verdict.reason
            assert verdict.on_person
        else:
            assert runs.call_count > 0
