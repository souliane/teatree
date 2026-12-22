"""``company`` unless set; a blank value is unset; a set value wins a default row; only personal forces a floor on."""

import inspect
import os
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from unittest.mock import patch

import pytest

from teatree import deployment_mode
from teatree.auto_tickets import AutoSource, can_auto_create
from teatree.core.models import Ticket
from teatree.core.models.ticket_start_record import SELF_REPAIR_SOURCE, SelfRepair
from teatree.deploy_layout import ENTRYPOINT
from teatree.deploy_roles import ROLE_SETTING
from teatree.deployment_mode import (
    AUTO_TICKETS_SETTING,
    DISABLED_LOOPS_SETTING,
    MODE_SETTING,
    NONE_LISTED,
    OFF,
    ON,
    PERSONAL_ACTIONS_SETTING,
    SELF_IMPROVE_ACT_SETTING,
    SELF_IMPROVE_FILE_SETTING,
    SELF_IMPROVE_OBSERVE_SETTING,
    SWITCHES,
    Reading,
    RowKind,
    Source,
    Switch,
)
from teatree.loop.self_improve import actions
from teatree.loops import self_improve_cycle
from tests._ci_workflows import REPO_ROOT

PERSONAL = {MODE_SETTING: "personal"}
EXAMPLE = "FACTORY_EXAMPLE_SWITCH"


@contextmanager
def deployed(values: Mapping[str, str]) -> Generator[None]:
    """The process environment with *values* set and the mode, the role and every switch unset."""
    with patch.dict(os.environ, values):
        for name in {MODE_SETTING, ROLE_SETTING, *SWITCHES} - values.keys():
            os.environ.pop(name, None)
        yield


def _starts_its_own_repair() -> bool:
    return SelfRepair.filed(Ticket(extra={"source": SELF_REPAIR_SOURCE}))


#: Each wired switch observed through its own reader: whether the behaviour it gates runs.
GATED: dict[str, Callable[[], bool]] = {
    SELF_IMPROVE_OBSERVE_SETTING: self_improve_cycle.chain_on,
    SELF_IMPROVE_FILE_SETTING: actions.files_findings,
    SELF_IMPROVE_ACT_SETTING: _starts_its_own_repair,
    AUTO_TICKETS_SETTING: lambda: can_auto_create(AutoSource.INTAKE),
}
#: Whether each gated behaviour runs in personal where its switch is unset; in company every one runs.
RUNS_IN_PERSONAL = {
    SELF_IMPROVE_OBSERVE_SETTING: True,
    SELF_IMPROVE_FILE_SETTING: False,
    SELF_IMPROVE_ACT_SETTING: False,
    AUTO_TICKETS_SETTING: True,
}
#: How a row that is not a plain switch spells on and off.
SPELLED = {AUTO_TICKETS_SETTING: {ON: AutoSource.INTAKE.value, OFF: NONE_LISTED}}

#: A row whose value is a list, not on or off; its own reader's tests cover it (``tests/test_personal_actions.py``,
#: ``tests/teatree_boot/test_boot_converge.py``).
LIST_ROWS = frozenset({PERSONAL_ACTIONS_SETTING, DISABLED_LOOPS_SETTING})
DEFAULT_ROWS = sorted(
    name for name, switch in SWITCHES.items() if switch.kind is RowKind.DEFAULT and name not in LIST_ROWS
)


@pytest.mark.parametrize("name", DEFAULT_ROWS)
@pytest.mark.parametrize(
    ("mode", "value", "runs"),
    [
        pytest.param("", None, True, id="company-unset"),
        pytest.param("", " ", True, id="company-blank"),
        pytest.param("", OFF, False, id="company-off"),
        pytest.param("", ON, True, id="company-on"),
        pytest.param("personal", None, None, id="personal-unset"),
        pytest.param("personal", "\t", None, id="personal-blank"),
        pytest.param("personal", ON, True, id="personal-on"),
        pytest.param("personal", OFF, False, id="personal-off"),
    ],
)
def test_each_switch_gates_its_reader_by_the_set_value_else_by_the_mode(
    name: str, mode: str, value: str | None, *, runs: bool | None
) -> None:
    env = {MODE_SETTING: mode} | ({} if value is None else {name: SPELLED.get(name, {}).get(value, value)})

    with deployed(env):
        assert GATED[name]() is (RUNS_IN_PERSONAL[name] if runs is None else runs)
    assert sorted(GATED) == DEFAULT_ROWS == sorted(RUNS_IN_PERSONAL)


@pytest.mark.parametrize(
    ("kind", "env", "value", "source"),
    [
        pytest.param(RowKind.DEFAULT, {}, None, Source.DEFAULT, id="default-unset"),
        pytest.param(RowKind.DEFAULT, {MODE_SETTING: " "}, None, Source.DEFAULT, id="default-blank-mode"),
        pytest.param(RowKind.DEFAULT, PERSONAL, OFF, Source.MODE, id="default-personal"),
        pytest.param(RowKind.DEFAULT, {**PERSONAL, EXAMPLE: " \t"}, OFF, Source.MODE, id="default-personal-blank"),
        pytest.param(RowKind.DEFAULT, {**PERSONAL, EXAMPLE: " on "}, ON, Source.SET, id="default-personal-set-on"),
        pytest.param(RowKind.DEFAULT, {EXAMPLE: ""}, None, Source.DEFAULT, id="default-company-blank"),
        pytest.param(RowKind.DEFAULT, {EXAMPLE: OFF}, OFF, Source.SET, id="default-company-set-off"),
        pytest.param(RowKind.FLOOR, {}, None, Source.DEFAULT, id="floor-unset"),
        pytest.param(RowKind.FLOOR, {EXAMPLE: " "}, None, Source.DEFAULT, id="floor-company-blank"),
        pytest.param(RowKind.FLOOR, {EXAMPLE: "0"}, "0", Source.SET, id="floor-company-zero"),
        pytest.param(RowKind.FLOOR, {EXAMPLE: OFF}, OFF, Source.SET, id="floor-company-off"),
        pytest.param(RowKind.FLOOR, PERSONAL, ON, Source.MODE, id="floor-personal"),
        pytest.param(RowKind.FLOOR, {**PERSONAL, EXAMPLE: ""}, ON, Source.MODE, id="floor-personal-blank"),
        pytest.param(RowKind.FLOOR, {**PERSONAL, EXAMPLE: OFF}, ON, Source.SET, id="floor-personal-off"),
    ],
)
def test_a_row_reads_its_set_value_else_what_the_mode_implies(
    kind: RowKind, env: dict[str, str], value: str | None, source: Source
) -> None:
    switch = Switch(EXAMPLE, "example.py", kind, OFF if kind is RowKind.DEFAULT else ON)

    with patch.dict(SWITCHES, {EXAMPLE: switch}):
        asked = (
            deployment_mode.floor_on(EXAMPLE, env) is (value not in {None, OFF})
            if kind is RowKind.FLOOR
            else deployment_mode.switch_value(EXAMPLE, env) == value
        )

    assert (switch.read(env), asked) == (Reading(EXAMPLE, value, source), True)


@pytest.mark.parametrize(
    ("declared", "company"),
    [("", True), (" company ", True), ("personal", False), ("personl", False)],
)
def test_only_a_readable_company_mode_is_company(declared: str, *, company: bool) -> None:
    assert deployment_mode.is_company({MODE_SETTING: declared}) is company


@pytest.mark.parametrize(
    ("recorded", "declared", "refusal"),
    [
        (None, "", ""),
        (None, "personal", ""),
        (deployment_mode.DeploymentMode.COMPANY, "", ""),
        (deployment_mode.DeploymentMode.COMPANY, " company ", ""),
        (deployment_mode.DeploymentMode.COMPANY, "personal", "change personal"),
        (deployment_mode.DeploymentMode.PERSONAL, "", "the setting is unset"),
        (deployment_mode.DeploymentMode.PERSONAL, " ", "the setting is unset"),
        (deployment_mode.DeploymentMode.PERSONAL, "personal", ""),
        (deployment_mode.DeploymentMode.PERSONAL, "company", "records personal"),
        (deployment_mode.DeploymentMode.PERSONAL, "personl", "is not a deployment mode"),
    ],
)
def test_a_role_starts_only_on_the_mode_the_instance_recorded_and_company_unset_starts_as_before(
    recorded: deployment_mode.DeploymentMode | None, declared: str, refusal: str
) -> None:
    said = deployment_mode.start_refusal(recorded, {MODE_SETTING: declared})

    assert (refusal in said, bool(said)) == (True, bool(refusal))


@pytest.mark.parametrize("declared", ["personl", "Personal", "company,personal", "0"])
def test_an_unknown_mode_raises_for_the_configuration_switches(declared: str) -> None:
    with pytest.raises(ValueError, match=MODE_SETTING):
        deployment_mode.current({MODE_SETTING: declared})
    with deployed({MODE_SETTING: declared}):
        for gated in GATED.values():
            with pytest.raises(ValueError, match=declared):
                gated()


def test_every_role_checks_its_deployment_mode_before_the_entrypoint_starts_anything() -> None:
    entrypoint = (REPO_ROOT / ENTRYPOINT).read_text(encoding="utf-8")
    check = "python -P -m teatree.deployment_mode check || exit 64"

    assert entrypoint.count(check) == 1
    assert entrypoint.index(check) < entrypoint.index('case "$ROLE" in')


def test_the_seven_differences_are_rows_of_the_switch_table() -> None:
    assert {name: row.reader for name, row in SWITCHES.items() if row.kind is RowKind.DIFFERENCE} == {
        "one_account": "deployment_mode.py",
        "no_factory_name": "visibility.py",
        "colleague_approval": "seam_default/repos.py",
        "review_admission": "core/review/pr_open_state.py",
        "start_card": "ticket_intake/standing_start.py",
        "one_admin_caller": "user_secrets/personal_access.py",
        "one_github_login": "forge_identity/readers.py",
    }


@pytest.mark.parametrize(("mode", "held"), [("", False), (" company ", False), ("personal", True), ("unknown", True)])
def test_differences_follow_only_the_mode(mode: str, *, held: bool) -> None:
    differences = [row for row in SWITCHES.values() if row.kind is RowKind.DIFFERENCE]
    assert differences
    for row in differences:
        assert deployment_mode.holds(row.name, {MODE_SETTING: mode, row.name: OFF if held else ON}) is held


def test_a_setting_is_not_a_mode_difference() -> None:
    with pytest.raises(TypeError, match=SELF_IMPROVE_FILE_SETTING):
        deployment_mode.holds(SELF_IMPROVE_FILE_SETTING)


def test_is_personal_accepts_only_the_environment() -> None:
    assert list(inspect.signature(deployment_mode.is_personal).parameters) == ["env"]
