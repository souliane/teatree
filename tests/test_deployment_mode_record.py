"""Every role that reaches the control database checks its mode setting against the mode recorded at first init."""

from pathlib import Path

import pytest

from teatree.config.control_database import URL_SETTING
from teatree.core.models import DeploymentModeRecord
from teatree.deploy_layout import ENTRYPOINT
from teatree.deploy_roles import EX_USAGE
from teatree.deployment_mode import MODE_SETTING, DeploymentMode
from teatree.deployment_mode_record import _RECORDED, RECORD_TABLE, check
from tests._ci_workflows import REPO_ROOT
from tests._control_db_faults import UNREACHABLE_CONTROL_DB_URL, url_of_a_database_without_the_tables
from tests._control_store import ControlStore

COMPANY, PERSONAL = DeploymentMode.COMPANY, DeploymentMode.PERSONAL


def _record(store: ControlStore, mode: DeploymentMode) -> None:
    store.execute(
        "INSERT INTO teatree_deployment_mode_record (id, mode, recorded_at, changed_at) VALUES (1, %s, now(), now())",
        (mode,),
    )


class TestTheStartCheck:
    @pytest.mark.parametrize(
        ("recorded", "setting", "status"),
        [
            (None, "", 0),
            (None, "personal", 0),
            (COMPANY, "", 0),
            (COMPANY, "company", 0),
            (COMPANY, "personal", EX_USAGE),
            (PERSONAL, "", EX_USAGE),
            (PERSONAL, " personal ", 0),
            (PERSONAL, "company", EX_USAGE),
        ],
    )
    def test_refuses_a_personal_record_without_its_setting_and_any_setting_the_record_disagrees_with(
        self,
        control_store: ControlStore,
        recorded: DeploymentMode | None,
        setting: str,
        status: int,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        if recorded is not None:
            _record(control_store, recorded)

        assert check({URL_SETTING: control_store.url, MODE_SETTING: setting}) == status
        assert ("FATAL refusing to start" in capsys.readouterr().err) is (status == EX_USAGE)

    def test_a_database_without_the_table_starts_as_before(
        self, control_store: ControlStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        url = url_of_a_database_without_the_tables(control_store)

        assert check({URL_SETTING: url, MODE_SETTING: "personal"}) == 0
        assert "recorded nothing yet" in capsys.readouterr().out

    def test_a_database_that_cannot_be_read_is_reported_and_the_role_starts_on_its_setting(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert check({URL_SETTING: UNREACHABLE_CONTROL_DB_URL}) == 0
        assert "WARN the recorded mode was not read" in capsys.readouterr().err

    def test_a_role_with_no_control_database_checks_nothing(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert check({MODE_SETTING: "personal"}) == 0
        assert capsys.readouterr() == ("", "")


def test_the_cold_read_and_the_model_name_one_table() -> None:
    assert (DeploymentModeRecord._meta.db_table, RECORD_TABLE in _RECORDED) == (RECORD_TABLE, True)


def test_every_role_that_reaches_the_database_checks_and_init_records_right_after_its_migrations() -> None:
    entrypoint = (REPO_ROOT / ENTRYPOINT).read_text(encoding="utf-8")
    django_roles = entrypoint[entrypoint.index("agent-run | egress-proxy | wait-for-init) ;;") :]
    prepare = entrypoint.index("    converge prepare\n")

    assert entrypoint.count("python -P -m teatree.deployment_mode_record check || exit 64") == 1
    assert django_roles.index("deployment_mode_record check") < django_roles.index("esac")
    assert entrypoint.index("python -P -m teatree deployment_mode record || exit 64") > prepare
    assert Path(REPO_ROOT / ENTRYPOINT).is_file()
