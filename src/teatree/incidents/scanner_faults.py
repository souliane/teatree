import datetime as dt
import logging

from django.db import transaction
from django.utils import timezone

from teatree.box_probe.forge_reach_record import READ_SPAN, ForgeReachRecord
from teatree.core.models.scanner_fault import ScannerFault
from teatree.incidents.forge_outage import ForgeOutage
from teatree.loop.scanner_error_notice import notify_scanner_error
from teatree.ops.models import ScannerFaultOutage
from teatree.types import ScannerError

logger = logging.getLogger(__name__)


def record_scanner_failure(label: str, error_class: str, detail: str) -> None:
    explained = ForgeOutage.read(timezone.now()).explains(error_class, detail)
    verdict = ScannerFaultOutage.objects.filter(scanner=label)
    if verdict.exists() == explained:
        ScannerFault.objects.record_failure(label, error_class, detail)
        return
    # Only a verdict flip needs the two writes to commit together, so only it opens a transaction.
    with transaction.atomic():
        ScannerFault.objects.record_failure(label, error_class, detail)
        if explained:
            ScannerFaultOutage.objects.get_or_create(scanner=label)
        else:
            verdict.delete()


def notify_scanner_fault(label: str, exc: ScannerError, overlay: str) -> None:
    if ForgeOutage.read(timezone.now()).explains(exc.error_class.value, exc.detail or str(exc)):
        logger.info("scanner %s: no per-scanner message, the connect probe confirms the outage", label)
        return
    notify_scanner_error(label=label, exc=exc, overlay=overlay)


def unexplained_scanner_faults(cutoff: dt.datetime) -> list[ScannerFault]:
    judged_at_failure = ScannerFaultOutage.objects.values("scanner")
    faults = list(ScannerFault.objects.recent_open(cutoff).exclude(scanner__in=judged_at_failure))
    if not faults:
        return []
    now = timezone.now()
    oldest = min(fault.last_failed_at for fault in faults)
    record = ForgeReachRecord.read(now, span=now - oldest + READ_SPAN)
    return [
        fault
        for fault in faults
        if not ForgeOutage.of(record, fault.last_failed_at).explains(fault.error_class, fault.detail)
    ]
