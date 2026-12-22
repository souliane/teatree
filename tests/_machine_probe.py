"""The machine reading the suite pins, shared by the conftest fixture and its guard.

``read_machine_signal`` reads this box's free memory, its 1-minute load and its core
count, and every admission verdict is derived from all three — so an unpinned suite
lets the runner decide, and the failure surfaces in scanner and dispatch tests that
never mention machine capacity. Memory brakes at/under ``RAM_BRAKE_FLOOR_GB``; the core count IS the WRITE ceiling
(``floor(cores * admission_write_concurrency_per_core)``), so at the shipped factor a 2-vCPU runner
admits one concurrent dispatch and "two ticks claim two tasks" fails on a property of the runner.
The root disk's fill is read the same way by ``precheck_budget`` and the provision gate, and holds both at
``DEFAULT_DISK_CRIT_PERCENT``.

Each value is an exact sentinel rather than merely a healthy one, so a guard asserting
it goes red on an unpinned probe in EVERY environment, not only on a starved box.
"""

from teatree.core.admission.measured_admission import CAPACITY
from teatree.utils.ram_scope import RamHeadroom

PINNED_AVAILABLE_RAM_MIB = 64 * 1024

#: A root disk far under ``DEFAULT_DISK_CRIT_PERCENT``, which the self-improve budget and the provision gate hold at.
PINNED_DISK_USED_PERCENT = 20.0

#: An idle box, so nothing rides on what else the runner is doing.
PINNED_LOAD1 = 0.25

#: Eight cores → a WRITE ceiling of 4, enough for the several-concurrent-claim tests to
#: measure the claim CAS rather than the runner's vCPU allocation.
PINNED_CORES = 8

#: Measured admission answers one nominal seat until a host sample exists, and the capacity hook an overlay
#: installs is absent in the core's own environment, so the suite pins the seats a healthy eight-core host
#: measures: the count the tests above this line call the WRITE ceiling.
PINNED_ADMISSION_SEATS = PINNED_CORES // 2


def measured_line(value: float, danger: float) -> dict[str, float | str | None]:
    return {"value": value, "source": "pinned", "age": 0.0, "scope": "host", "danger": danger}


def pinned_capacity_inputs() -> dict[str, dict[str, float | str | None]]:
    """Every capacity line of a healthy host, each well over its danger line (the loop lane refuses an unmeasured one).

    Built over ``CAPACITY``, so a capacity line added to production is pinned healthy here without a second list.
    """
    return {name: measured_line(40.0, 8.0) for name in sorted(CAPACITY)}


def pinned_ram_headroom() -> RamHeadroom:
    """The pinned reading, scope-qualified so ``box_watermark_mib`` answers with it."""
    return RamHeadroom(
        available_mib=PINNED_AVAILABLE_RAM_MIB,
        cgroup_limit_mib=None,
        host_available_mib=PINNED_AVAILABLE_RAM_MIB,
    )


def pinned_load_and_cores() -> tuple[float, int]:
    return PINNED_LOAD1, PINNED_CORES


def pinned_disk_used_percent() -> float:
    return PINNED_DISK_USED_PERCENT
