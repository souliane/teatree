"""Integration tests for the Django-free cold reader of the config store.

Every test seeds REAL rows into the committed control store and reads them back through
`cold_reader` over its own PostgreSQL connection, so the fail-open and confirmed-read
behaviour is exercised against an actual database rather than a stub.
"""

import pytest

from teatree.config import cold_reader
from teatree.config.control_database import URL_SETTING
from tests._control_db_faults import UNREACHABLE_CONTROL_DB_URL, url_of_a_database_without_the_tables
from tests._control_store import ControlStore


class TestReadSettingFailsOpen:
    def test_no_control_database_returns_none(self) -> None:
        assert cold_reader.read_setting("mode") is None

    def test_missing_table_returns_none(self, control_store: ControlStore) -> None:
        assert cold_reader.read_setting("mode", db_url=url_of_a_database_without_the_tables(control_store)) is None

    def test_missing_row_returns_none(self, control_store: ControlStore) -> None:
        control_store.set_setting("mode", "auto")
        assert cold_reader.read_setting("absent_key") is None

    def test_unreachable_server_returns_none(self) -> None:
        assert cold_reader.read_setting("mode", db_url=UNREACHABLE_CONTROL_DB_URL) is None

    def test_explicit_url_wins_over_the_environment(
        self, control_store: ControlStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        control_store.set_setting("mode", "auto")
        monkeypatch.setenv(URL_SETTING, UNREACHABLE_CONTROL_DB_URL)
        assert cold_reader.read_setting("mode", db_url=control_store.url) == "auto"

    def test_scope_selects_the_overlay_row(self, control_store: ControlStore) -> None:
        control_store.set_setting("mode", "auto")
        control_store.set_setting("mode", "interactive", scope="my-overlay")
        assert cold_reader.read_setting("mode", scope="my-overlay") == "interactive"
        assert cold_reader.read_setting("mode") == "auto"


class TestReadSettingConfirmed:
    """`read_setting_confirmed` separates an ABSENT value from an UNREADABLE store.

    `read_setting` collapses both to `None`, which is right for a caller that fails open — and
    exactly wrong for a security gate, which read "no row" out of a DB that was
    merely unreachable and opened itself.
    """

    def test_present_value_is_readable(self, control_store: ControlStore) -> None:
        control_store.set_setting("mode", "auto")
        read = cold_reader.read_setting_confirmed("mode")
        assert (read.value, read.readable) == ("auto", True)

    def test_no_control_database_is_readable_absence(self) -> None:
        read = cold_reader.read_setting_confirmed("mode")
        assert (read.value, read.readable) == (None, True)

    def test_missing_row_is_readable_absence(self, control_store: ControlStore) -> None:
        control_store.set_setting("mode", "auto")
        read = cold_reader.read_setting_confirmed("absent_key")
        assert (read.value, read.readable) == (None, True)

    def test_missing_table_is_unreadable(self, control_store: ControlStore) -> None:
        url = url_of_a_database_without_the_tables(control_store)
        assert cold_reader.read_setting_confirmed("mode", db_url=url).readable is False

    def test_unreachable_server_is_unreadable(self) -> None:
        read = cold_reader.read_setting_confirmed("operator_oauth_apps", db_url=UNREACHABLE_CONTROL_DB_URL)
        assert (read.value, read.readable) == (None, False)


class TestTypedWrappers:
    @pytest.fixture
    def url(self, control_store: ControlStore) -> str:
        control_store.set_settings(
            {
                "flag_on": True,
                "flag_off": False,
                "flag_quoted": "false",
                "budget": 5,
                "budget_bool": True,
                "label": "hello",
                "label_int": 7,
                "items": ["a", "b"],
                "nested": {"x": [1, 2], "y": {"z": 3}},
                "worker_quiescing": True,
                "foreign_branch_push_gate_enabled": False,
                "contribute_plugin_dir": "false",
                "factory_commit_identity": "hello",
                "active_loop_schedule": 7,
                "umbrella_issue_labels": ["a", "b"],
                "review_skill_alternates": {"unexpected": True},
            }
        )
        return control_store.url

    def test_read_setting_round_trips_every_shape(self, url: str) -> None:
        assert cold_reader.read_setting("flag_on", db_url=url) is True
        assert cold_reader.read_setting("flag_off", db_url=url) is False
        assert cold_reader.read_setting("budget", db_url=url) == 5
        assert cold_reader.read_setting("label", db_url=url) == "hello"
        assert cold_reader.read_setting("items", db_url=url) == ["a", "b"]
        assert cold_reader.read_setting("nested", db_url=url) == {"x": [1, 2], "y": {"z": 3}}

    def test_bool_setting_strict(self, url: str) -> None:
        assert cold_reader.bool_setting("worker_quiescing", db_url=url) is True
        assert cold_reader.bool_setting("foreign_branch_push_gate_enabled", db_url=url) is False
        # A quoted "false" is a str, not a bool → default stands (mirrors
        # teatree_settings). The false declaration makes this anti-vacuous: a naive
        # bool("false") would be truthy and return True, not the default.
        assert cold_reader.bool_setting("contribute_plugin_dir", db_url=url) is False
        assert cold_reader.bool_setting("out_of_band_merge_gate_enabled", db_url=url) is True

    def test_str_setting_strict(self, url: str) -> None:
        assert cold_reader.str_setting("factory_commit_identity", db_url=url) == "hello"
        assert cold_reader.str_setting("active_loop_schedule", db_url=url) == ""
        assert cold_reader.str_setting("dream_umbrella_url", db_url=url) == ""

    def test_list_setting_strict(self, url: str) -> None:
        assert cold_reader.list_setting("umbrella_issue_labels", db_url=url) == ["a", "b"]
        assert cold_reader.list_setting("review_skill_alternates", db_url=url) == []
        assert cold_reader.list_setting("renovate_author_logins", db_url=url) == []

    def test_mapping_setting_strict(self, url: str) -> None:
        assert cold_reader.mapping_setting("nested", db_url=url) == {"x": [1, 2], "y": {"z": 3}}
        # A non-dict stored value (a str) → empty dict, not the raw value.
        assert cold_reader.mapping_setting("label", db_url=url) == {}
        assert cold_reader.mapping_setting("absent", db_url=url) == {}

    def test_scope_chain_prefers_the_first_scope_holding_a_value(self, control_store: ControlStore) -> None:
        control_store.set_setting("factory_commit_identity", "global")
        control_store.set_setting("factory_commit_identity", "overlay", scope="my-overlay")
        assert cold_reader.str_setting("factory_commit_identity", scope_chain=("my-overlay", "")) == "overlay"
        assert cold_reader.str_setting("factory_commit_identity", scope_chain=("other", "")) == "global"

    @pytest.mark.parametrize("unread_url", [None, UNREACHABLE_CONTROL_DB_URL], ids=["no-database", "unreachable"])
    def test_wrappers_answer_their_declared_defaults_without_a_readable_store(self, unread_url: str | None) -> None:
        assert cold_reader.bool_setting("foreign_branch_push_gate_enabled", db_url=unread_url) is True
        assert cold_reader.str_setting("factory_commit_identity", db_url=unread_url) == ""
        assert cold_reader.list_setting("umbrella_issue_labels", db_url=unread_url) == ["epic", "umbrella", "tracking"]


class TestMainEntry:
    @pytest.fixture(autouse=True)
    def _seeded_store(self, control_store: ControlStore) -> None:
        control_store.set_settings({"mode": "auto", "budget": 5, "nested": {"x": [1]}})

    def test_prints_str_value_raw(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert cold_reader.main(["mode"]) == 0
        assert capsys.readouterr().out == "auto\n"

    def test_prints_non_str_value_as_json(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert cold_reader.main(["budget"]) == 0
        assert capsys.readouterr().out == "5\n"
        assert cold_reader.main(["nested"]) == 0
        assert capsys.readouterr().out == '{"x": [1]}\n'

    def test_absent_key_prints_nothing(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert cold_reader.main(["absent"]) == 0
        assert capsys.readouterr().out == ""

    def test_no_args_prints_nothing(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert cold_reader.main([]) == 0
        assert capsys.readouterr().out == ""
