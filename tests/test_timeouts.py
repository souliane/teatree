"""Tests for the lifecycle timeout constants."""

import pytest

from teatree.timeouts import (
    CORE_DEFAULTS,
    DB_IMPORT,
    DOCKER_COMPOSE_BUILD,
    DOCKER_COMPOSE_DOWN,
    DOCKER_COMPOSE_UP,
    PRE_RUN_STEP,
    PROVISION_STEP,
    SETUP,
    START,
    TimeoutConfig,
)


class TestTimeoutConfig:
    def test_defaults(self) -> None:
        cfg = TimeoutConfig()
        assert cfg.get(SETUP) == 120
        assert cfg.get(START) == 60
        assert cfg.get(DB_IMPORT) == 180

    def test_custom_values(self) -> None:
        cfg = TimeoutConfig(values={SETUP: 300, START: 90})
        assert cfg.get(SETUP) == 300
        assert cfg.get(START) == 90

    def test_zero_disables_timeout(self) -> None:
        cfg = TimeoutConfig(values={SETUP: 0})
        assert cfg.get(SETUP) is None

    def test_unknown_operation_uses_default(self) -> None:
        cfg = TimeoutConfig(values={})
        assert cfg.get(SETUP) == CORE_DEFAULTS[SETUP]

    def test_completely_unknown_operation_returns_120(self) -> None:
        cfg = TimeoutConfig(values={})
        assert cfg.get("nonexistent_operation") == 120

    def test_docker_compose_build_uses_600s_default(self) -> None:
        """First-time image builds need a long default, not the 120s fallback.

        Regression: ``docker_compose_build`` was missing from CORE_DEFAULTS,
        so ``get`` fell through to the hardcoded 120 for unknown operations —
        timing out first-time compiled sidecar builds at 120s.
        """
        cfg = TimeoutConfig()
        assert cfg.get(DOCKER_COMPOSE_BUILD) == 600
        assert CORE_DEFAULTS[DOCKER_COMPOSE_BUILD] == 600

    def test_frozen(self) -> None:
        cfg = TimeoutConfig()
        with pytest.raises(AttributeError):
            cfg.values = {}  # ty: ignore[invalid-assignment] — the assignment IS the assertion: asserted to raise.


class TestEveryOperationHasADefault:
    def test_all_operations_have_a_positive_default(self) -> None:
        cfg = TimeoutConfig()
        for op in (
            SETUP,
            START,
            DB_IMPORT,
            DOCKER_COMPOSE_UP,
            DOCKER_COMPOSE_BUILD,
            DOCKER_COMPOSE_DOWN,
            PROVISION_STEP,
            PRE_RUN_STEP,
        ):
            val = cfg.get(op)
            assert val is not None, f"{op} should not be None"
            assert val > 0, f"{op} should have a positive default"
