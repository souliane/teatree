from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from datetime import datetime

    from teatree.core.admission_pressure import QuotaSignal
    from teatree.core.managers_admission import RunPlaces
    from teatree.core.models import Task


@dataclass
class AdmissionHooks:
    quota_signal: "Callable[[datetime | None], QuotaSignal] | None" = None
    capacity: "Callable[[], RunPlaces | None] | None" = None
    token_brakes: Callable[[], bool] | None = None
    unmeasured: Callable[[str], None] | None = None
    paid_lane: Callable[[], bool] | None = None
    own_pool_work: "Callable[[Task], bool] | None" = None

    def runs_are_paid(self) -> bool:
        """Whether dispatched runs now spend a paid lane, so the subscription quota no longer binds them."""
        return self.paid_lane is not None and self.paid_lane()

    def token_brakes_apply(self) -> bool:
        return self.token_brakes() if self.token_brakes is not None else True

    def instance_credentials_hold(self, task: "Task") -> bool:
        """Whether the instance's token outage and quota hold *task*; a person's own pool alone decides their work."""
        return self.own_pool_work is None or not self.own_pool_work(task)


hooks = AdmissionHooks()
