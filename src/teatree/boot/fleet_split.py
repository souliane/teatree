"""The loops a deploy holds off on the box: the reason each force-off carries, and whether one is the deploy's own."""

#: Held off by an earlier default; only that policy's own force-off is handed back, never a person's override.
RETIRED_FLEET_SCOPED_LOOPS = ("review", "inbox", "directive_loop")


def named_loops(raw: str) -> list[str]:
    return [name for field in raw.split(",") if (name := "".join(field.split()))]


def held_by_the_deploy(loop: str, reason: str) -> bool:
    """Whether *loop* is off because the instance's configuration names it, which no person has to confirm."""
    return reason == force_off_reason(loop)


def force_off_reason(loop: str) -> str:
    return f"FACTORY_DISABLED_LOOPS: {loop} is held off on this instance"
