# test-path: cross-cutting — the hook router reads the config store in the control database (teatree.config).
"""The ``[teatree] <flag>`` reader of a gate goes through ``teatree_settings.teatree_bool_setting``.

That helper resolves a gate flag from the canonical ``ConfigSetting`` store via the
Django-free ``cold_reader``.

Each reader (declared default ``True``) returns ``True`` on a missing/unreadable store and
on any value except a real DB boolean ``false`` (a JSON string ``"false"`` does NOT
disable). The generic helper semantics are pinned by the config twin
``tests/config/test_teatree_settings_db_flip.py``; this file drives each
reader end-to-end and proves the delegation.

The delegation assertions are anti-vacuous: monkeypatching the helper flips every
reader's output, which can only happen if the reader routes through it.
"""

import pytest

from hooks.scripts import skill_loading_gate
from teatree.config.control_database import URL_SETTING
from tests._control_db_faults import UNREACHABLE_CONTROL_DB_URL
from tests._control_store import ControlStore

# (reader function name, [teatree] key) — every [teatree]-table boolean flag reader.
_FAIL_OPEN_READERS: tuple[tuple[str, str], ...] = (("_skill_loading_gate_enabled", "skill_loading_gate_enabled"),)


@pytest.fixture(params=["empty-store", "unreachable-store"])
def store_without_the_flag(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    if request.param == "empty-store":
        request.getfixturevalue("control_store")
    else:
        monkeypatch.setenv(URL_SETTING, UNREACHABLE_CONTROL_DB_URL)


class TestFailOpenReadersBehavior:
    @pytest.mark.parametrize(("reader", "key"), _FAIL_OPEN_READERS)
    @pytest.mark.usefixtures("store_without_the_flag")
    def test_defaults_enabled_without_config(self, reader: str, key: str) -> None:
        assert getattr(skill_loading_gate, reader)() is True

    @pytest.mark.parametrize(("reader", "key"), _FAIL_OPEN_READERS)
    def test_bare_false_disables(self, reader: str, key: str, control_store: ControlStore) -> None:
        control_store.set_settings({key: False})
        assert getattr(skill_loading_gate, reader)() is False

    @pytest.mark.parametrize(("reader", "key"), _FAIL_OPEN_READERS)
    def test_quoted_false_does_not_disable(self, reader: str, key: str, control_store: ControlStore) -> None:
        control_store.set_settings({key: "false"})
        assert getattr(skill_loading_gate, reader)() is True


class TestReadersDelegateToHelper:
    """Patching the helper flips every reader's output.

    Anti-vacuous: that flip can only happen if the reader routes through
    ``teatree_bool_setting``.
    """

    @pytest.mark.parametrize(("reader", "key"), _FAIL_OPEN_READERS)
    def test_fail_open_reader_routes_through_helper(
        self, reader: str, key: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[tuple[str, bool | None]] = []

        def _fake(name: str, *, default: bool | None = None) -> bool:
            seen.append((name, default))
            return False

        monkeypatch.setattr(skill_loading_gate, "teatree_bool_setting", _fake)
        # The opposite verdict makes a direct default read fail this test.
        assert getattr(skill_loading_gate, reader)() is False
        assert (key, None) in seen
