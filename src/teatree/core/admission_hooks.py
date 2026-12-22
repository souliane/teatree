import datetime as dt
import traceback
from pathlib import Path
from typing import TYPE_CHECKING

from django.core.exceptions import ImproperlyConfigured
from django.utils import timezone

from teatree.core.admission_pressure import QuotaSignal
from teatree.core.factory.report import ReportKind, report
from teatree.core.overlay_loader import get_all_overlays
from teatree.llm.rate_limits import used_fraction

if TYPE_CHECKING:
    from teatree.core.managers_admission import RunPlaces

SOURCE_ROOT = Path(__file__).resolve().parents[2]


def overlay_run_places() -> "RunPlaces | None":
    """The places of the overlay that holds the fewest, or ``None`` when no overlay names any."""
    answers = (hook() for overlay in get_all_overlays().values() if (hook := overlay.admission_capacity) is not None)
    return min(
        (answer for answer in answers if answer is not None),
        key=lambda places: (places.total is None, places.total or 0),
        default=None,
    )


def token_brakes_apply() -> bool:
    try:
        choices = (overlay.token_brakes_apply for overlay in get_all_overlays().values())
        return next((choice for choice in choices if choice is not None), True)
    except ImproperlyConfigured:
        return True


def _source_path(filename: str) -> str:
    path = Path(filename)
    return str(path.relative_to(SOURCE_ROOT)) if path.is_relative_to(SOURCE_ROOT) else path.name


def _cause(error: BaseException) -> str:
    cause = f"probe raised {type(error).__name__}"
    if not (frames := traceback.extract_tb(error.__traceback__)):
        return cause
    return f"{cause} at {_source_path(frames[-1].filename)}:{frames[-1].lineno}"


def admission_unmeasured(subject: str, *, error: BaseException | None = None) -> None:
    """Alert that a reading admission needs is missing, so every lane is refused."""
    summary = f"{ReportKind.ADMISSION_UNMEASURED}: {subject}, {_cause(error)}" if error is not None else ""
    report(ReportKind.ADMISSION_UNMEASURED, subject=subject, summary=summary)


def read_quota_signal(now: dt.datetime | None = None) -> QuotaSignal:
    """Fold current instance credentials with fresh readings into the admission signal."""
    from teatree.credential_inventory import instance_ai_credentials, instance_subscription_readings

    moment = now or timezone.now()
    # The memoised inventory names the accounts, so the 5 s supervisor poll reads no setting.
    rows = list(instance_subscription_readings(credentials=instance_ai_credentials()))
    fresh_rows = [row for row in rows if row.is_fresh(moment)]
    all_exhausted = bool(rows) and len(fresh_rows) == len(rows) and all(row.is_exhausted for row in rows)
    sample = [row for row in fresh_rows if not row.is_exhausted] or (rows if all_exhausted else [])
    if not sample:
        return QuotaSignal(
            fresh=False,
            all_accounts_exhausted=False,
            weekly_utilization=0.0,
            short_utilization=0.0,
            seconds_to_weekly_reset=None,
        )
    # An unread window is headroom nobody measured; `used_fraction` reads it as fully free,
    # which is the fail-open the brake already applied when the cache stored it as 0.0.
    best = min(sample, key=lambda row: used_fraction(row.utilization_7d))
    reset = best.reset_7d
    return QuotaSignal(
        fresh=True,
        all_accounts_exhausted=all_exhausted,
        weekly_utilization=used_fraction(best.utilization_7d),
        short_utilization=min(used_fraction(row.utilization_5h) for row in sample),
        seconds_to_weekly_reset=(reset - moment).total_seconds() if reset is not None else None,
    )
