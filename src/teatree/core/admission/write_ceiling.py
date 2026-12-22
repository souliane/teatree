import math
from dataclasses import dataclass

from teatree.core.admission.runtime_hooks import hooks
from teatree.core.admission_pressure import QuotaSignal, weekly_pace


@dataclass(frozen=True)
class BudgetCapacity:
    physical: int
    pace: float | None

    @property
    def value(self) -> int:
        if self.pace is None or self.physical == 0:
            return self.physical
        return min(self.physical, max(1, math.floor(round(self.physical * min(1.0, self.pace), 9))))


def budget_capacity(quota: QuotaSignal, count: int) -> BudgetCapacity:
    paced = hooks.token_brakes_apply() and quota.fresh
    return BudgetCapacity(physical=count, pace=weekly_pace(quota) if paced else None)
