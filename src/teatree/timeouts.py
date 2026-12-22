"""Lifecycle timeouts in seconds. Zero disables the configured timeout. Compose shutdown then uses its default."""

from dataclasses import dataclass, field

# Operation names used as keys.
SETUP = "setup"
START = "start"
DB_IMPORT = "db_import"
DOCKER_COMPOSE_UP = "docker_compose_up"
DOCKER_COMPOSE_BUILD = "docker_compose_build"
DOCKER_COMPOSE_DOWN = "docker_compose_down"
PROVISION_STEP = "provision_step"
PRE_RUN_STEP = "pre_run_step"

CORE_DEFAULTS: dict[str, int] = {
    SETUP: 120,
    START: 60,
    DB_IMPORT: 180,
    DOCKER_COMPOSE_UP: 60,
    # First-time image builds (compiled sidecars) routinely exceed 120s.
    DOCKER_COMPOSE_BUILD: 600,
    DOCKER_COMPOSE_DOWN: 30,
    PROVISION_STEP: 120,
    PRE_RUN_STEP: 60,
}


@dataclass(frozen=True, slots=True)
class TimeoutConfig:
    """Resolved timeout values for all operations."""

    values: dict[str, int] = field(default_factory=lambda: dict(CORE_DEFAULTS))

    def get(self, operation: str) -> int | None:
        """Return timeout in seconds, or ``None`` if timeouts are disabled."""
        val = self.values.get(operation, CORE_DEFAULTS.get(operation, 120))
        return val if val > 0 else None
