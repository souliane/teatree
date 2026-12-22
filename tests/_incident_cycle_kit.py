import datetime as dt
from typing import ClassVar
from unittest.mock import patch

from django.test import TestCase

from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.models import SelfImproveFiring
from teatree.core.notify import notify_user_outcome
from teatree.core.notify_types import NotifyKind, NotifyReason
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.self_improve import ActionRung, BudgetVerdict, DetectorReport, Tier, run_tier
from teatree.loop.self_improve.actions import OwnerAlertDelivery
from teatree.loop.self_improve.detectors.base import DetectorScan, SelfImproveDetector
from teatree.loop.self_improve.repair_first import OwnerWaitChannel
from teatree.loop.self_improve.schedule import DeliveryRoutes
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.types import RawAPIDict

T0 = dt.datetime(2026, 10, 13, 8, 0, tzinfo=dt.UTC)  # 10:00 in Paris
HOUR = dt.timedelta(minutes=60)
RED_BUDGET = BudgetVerdict.skip("weekly quota")


class Incidents:
    name: ClassVar[str] = "fake_incident"
    tier: ClassVar[str] = "cheap"
    severity: ClassVar[str] = "warn"
    max_rung: ClassVar[str] = ActionRung.SLACK
    auto_fix: ClassVar[bool] = False
    always_on: ClassVar[bool] = True

    def __init__(self, *kinds: str) -> None:
        self.open = list(kinds or ("fake_failure",))
        self.evidence = "h1"

    def detect(self) -> list[DetectorReport]:
        return [
            DetectorReport(
                detector=self.name,
                dedup_key=f"fake_incident::{kind}",
                state_hash=self.evidence,
                severity="warn",
                max_rung=ActionRung.SLACK,
                requested_rung=ActionRung.SLACK,
                summary=f"{kind} keeps failing",
                payload={"kind": kind, "ids": [7, 9]},
            )
            for kind in self.open
        ]

    def scan(self) -> list[ScanSignal]:
        return []


class BudgetGated(Incidents):
    always_on: ClassVar[bool] = False


class QuietAlwaysOn(Incidents):
    name: ClassVar[str] = "quiet_always_on"

    def __init__(self) -> None:
        super().__init__()
        self.open = []


class Checked(Incidents):
    def __init__(self, *kinds: str, complete: bool = True) -> None:
        super().__init__(*kinds)
        self.complete = complete
        self.protected_keys: frozenset[str] = frozenset()
        self.dedup_prefix: str | None = None

    def detect_checked(self) -> DetectorScan:
        return DetectorScan(self.detect(), complete=self.complete, protected_keys=self.protected_keys)


class ProbeInert(Incidents):
    def detect(self) -> list[DetectorReport]:
        reports = super().detect()
        for report in reports:
            report.payload.update(kind="ram_probe_inert", requires_delivery=True)
        return reports


class Slack:
    def __init__(self) -> None:
        self.posts: list[RawAPIDict] = []
        self.refuse = False

    def open_dm(self, _user_id: str) -> str:
        return "D-OWNER"

    def post_message(self, **kwargs: object) -> RawAPIDict:
        if self.refuse:
            return {"ok": False, "error": "ratelimited"}
        self.posts.append(kwargs)
        return {"ok": True, "ts": f"1760000{len(self.posts):03d}.000100"}

    def get_permalink(self, **_: object) -> str:
        return ""


class IncidentEscalationCase(TestCase):
    def setUp(self) -> None:
        self.slack = Slack()
        self.alerts: list[str] = []
        for target in (
            patch("teatree.core.notify.resolve_owner_dm_backend", return_value=(self.slack, NotifyReason.NONE)),
            patch("teatree.core.notify.resolve_user_id", return_value="U-OWNER"),
        ):
            target.start()
            self.addCleanup(target.stop)

    def open_firing(
        self, *, kind: str, payload: RawAPIDict, last_action: str, state_hash: str = "h0"
    ) -> SelfImproveFiring:
        return SelfImproveFiring.objects.create(
            detector="fake_incident",
            dedup_key=f"fake_incident::{kind}",
            state_hash=state_hash,
            severity="warn",
            first_fired_at=T0 - 3 * HOUR,
            last_fired_at=T0 - 3 * HOUR,
            last_action=last_action,
            payload=payload,
        )

    def alert(self, report: DetectorReport, _existing: object) -> OwnerAlertDelivery:
        self.alerts.append(report.dedup_key)
        return OwnerAlertDelivery(sent=True)

    @staticmethod
    def wait_alert(text: str, key: str) -> OwnerAlertDelivery:
        outcome = notify_user_outcome(
            text, kind=NotifyKind.INFO, idempotency_key=key, audience=NotifyAudience.ADMIN_ESCALATION
        )
        return OwnerAlertDelivery(sent=outcome.sent, pulled=outcome.reason is NotifyReason.ROUTED_TO_PULL)

    def cycle(self, *detectors: SelfImproveDetector, at: dt.datetime, budget: BudgetVerdict | None = None) -> None:
        with patch("django.utils.timezone.now", return_value=at):
            run_tier(
                Tier.CHEAP,
                detectors=list(detectors),
                budget=budget or BudgetVerdict.allow(),
                delivery=DeliveryRoutes(
                    overlay_name=FACTORY_OVERLAY,
                    owner_alert=self.alert,
                    owner_wait=OwnerWaitChannel(deliver=self.wait_alert, quiet_now=lambda: False, wait=HOUR),
                ),
            )
