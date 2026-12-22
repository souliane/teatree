"""End-to-end: the DB-home config seed feeds the flipped cold-hook readers.

The coupled proof for the DB-home cutover: a NON-default gate value is written into
the ``ConfigSetting`` store (the seed a fresh setup performs, one
:meth:`ConfigSetting.objects.set_value` per key), then read back through the FLIPPED
``teatree_settings`` reader.

So the test exercises the ORM seed -> cold read chain with no
mocks of any half. RED if the seed drops a cold-hook key (the row is absent) OR
the reader stays on a stale source, which is the whole point of the cutover.
"""

import pytest
from django.db import connection
from django.test import TransactionTestCase

from hooks.scripts import teatree_settings
from teatree.config.control_database import URL_SETTING
from teatree.core.models import ConfigSetting
from tests._database_url import database_url_of


class TestSeedThenColdRead(TransactionTestCase):
    """``TransactionTestCase`` so the seeded rows are committed where the cold reader sees them.

    The cold reader opens a SEPARATE psycopg2 connection from ``FACTORY_CONTROL_DB_URL``, so the
    seed must be a real commit (not a rolled-back ``TestCase`` transaction) for it to read.
    """

    @pytest.fixture(autouse=True)
    def _cold_reader_on_the_seeded_database(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(URL_SETTING, database_url_of(connection.settings_dict))
        monkeypatch.delenv("XDG_DATA_HOME", raising=False)
        monkeypatch.delenv("T3_OVERLAY_NAME", raising=False)

    def _run_setup_seed(self, raw: dict) -> None:
        """Seed the store the way a fresh setup does — one ``set_value`` per global key."""
        for key, value in raw.get("teatree", {}).items():
            ConfigSetting.objects.set_value(key, value)

    def test_seeded_nondefault_gate_reads_through_cold_layer(self) -> None:
        self._run_setup_seed({"teatree": {"gate_relaxation_gate_enabled": False}})

        # The seed half: every cold-hook key landed a row in the GLOBAL scope.
        assert ConfigSetting.objects.get_effective("gate_relaxation_gate_enabled") is False

        # The flipped bool adapter returns the SEEDED non-default, not the in-code
        # default — so the gate stays disabled exactly as the user configured.
        assert teatree_settings.teatree_bool_setting("gate_relaxation_gate_enabled") is False

    def test_unseeded_gate_falls_to_in_code_default_after_seed(self) -> None:
        # A gate the seed did not configure has no seeded row, so the flipped reader
        # falls to its in-code default — a missing row never disables a default-on
        # gate (the fail-open parity crux).
        self._run_setup_seed({"teatree": {"gate_relaxation_gate_enabled": False}})

        assert teatree_settings.teatree_bool_setting("completion_claim_gate_enabled") is True
