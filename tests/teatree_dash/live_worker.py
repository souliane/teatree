"""A worker that runs, so a page that says whether TeaTree stands still has one to find."""

from datetime import timedelta

from django.utils import timezone

from teatree.core.loop_lease_manager import T3_MASTER_SLOT
from teatree.core.models import LoopLease


def a_worker_runs() -> None:
    until = timezone.now() + timedelta(hours=1)
    LoopLease.objects.create(name=T3_MASTER_SLOT, session_id="worker-1", lease_expires_at=until)
