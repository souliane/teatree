"""A stage's model and harness are one setting; the two per-phase keys it replaced survive only as tombstones."""

from tests.conformance._one_home import files_carrying

_RETIRED_KEYS = ("agent_phase_models", "agent_phase_harness")
_TOMBSTONES = {"src/teatree/config/known_settings.py", "src/teatree/core/migrations/0037_stage_models.py"}


def test_only_the_retirement_record_and_the_migration_name_the_per_phase_keys() -> None:
    assert files_carrying(_RETIRED_KEYS) == _TOMBSTONES
