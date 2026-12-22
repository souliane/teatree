import ast
from collections.abc import Callable, Mapping
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from teatree.agents.live_instance import instance_name
from teatree.core.backend_factory import OwnerMessagingTransport
from teatree.core.factory.health_signal import HealthSignal
from teatree.core.overlay_loader import get_overlay
from teatree.ops.models import Operator
from teatree.ops.models.operator import OperatorManager
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.seam_default.overlay import DefaultOverlay
from teatree.ticket_intake.factory_instance import FactoryInstance, doctor_check
from tests._db_failure import database_failure
from tests._followup_forge_kit import declare_setting
from tests._label_events_kit import COLLEAGUE, OWNER, registry

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("factory_scene")]

_BOX = {"factory_instance_name": "vm-box"}


@pytest.fixture(autouse=True)
def _owner_alone() -> None:
    registry()


@pytest.fixture(autouse=True)
def _the_box_is_named_by_its_overlays_row_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    """The moved suite names its box; these tests name it, or not, through the overlays row."""
    declare_setting(monkeypatch, "FACTORY_INSTANCE_NAME", "")


def _overlay(row: Mapping[str, object]) -> DefaultOverlay:
    overlay = DefaultOverlay()
    with patch("teatree.config.load_config", return_value=SimpleNamespace(raw={"overlays": {FACTORY_OVERLAY: row}})):
        overlay.config.apply_toml_overrides(FACTORY_OVERLAY)
    return overlay


def _presence_signals(row: Mapping[str, object]) -> list[HealthSignal]:
    return [signal for signal in _overlay(row).get_health_signals() if "factory-presence" in signal.fingerprint]


def _presence_warnings(row: Mapping[str, object]) -> list[str]:
    return [signal.fingerprint for signal in _presence_signals(row)]


def _reads_of_the_box_name(source: str) -> int:
    reads = 0
    for node in ast.walk(ast.parse(source)):
        is_attribute = isinstance(node, ast.Attribute) and node.attr == _NAME_SETTING
        is_getattr = (
            isinstance(node, ast.Call)
            and getattr(node.func, "id", "") == "getattr"
            and any(isinstance(arg, ast.Constant) and arg.value == _NAME_SETTING for arg in node.args)
        )
        reads += is_attribute or is_getattr
    return reads


_NAME_SETTING = "factory_instance_name"
_SRC = Path(__file__).resolve().parents[2] / "src"


class TestFactoryInstance:
    def test_the_health_signals_warn_until_an_overlays_row_names_the_box(self) -> None:
        assert _presence_warnings({}) == ["factory-presence:instance-name"]
        assert _presence_warnings({"factory_instance_name": "Not Valid"}) == ["factory-presence:instance-name"]
        assert _presence_warnings(_BOX) == []

    def test_a_registry_with_an_owner_and_a_second_operator_raises_no_warning(self) -> None:
        registry(OWNER, COLLEAGUE)

        assert _presence_warnings(_BOX) == []

    @pytest.mark.parametrize(
        "rows",
        [
            pytest.param(lambda: registry(""), id="empty"),
            pytest.param(lambda: registry("", COLLEAGUE), id="operators-only"),
            pytest.param(lambda: registry("", inactive=(OWNER,)), id="owner-inactive"),
        ],
    )
    def test_a_registry_with_no_active_owner_raises_the_operators_warning_naming_the_admin_page(
        self,
        rows: Callable[[], None],
    ) -> None:
        rows()
        (signal,) = [s for s in _presence_signals(_BOX) if s.fingerprint.endswith(":operators")]

        assert signal.severity == "warning"
        assert "/admin/ops/operator/" in signal.summary

    def test_an_active_operator_without_a_slack_id_is_named_in_a_warning(self) -> None:
        Operator.objects.create(gitlab_handle="no-slack")

        with patch.object(OwnerMessagingTransport, "chat_is_set_up", return_value=True):
            (signal,) = _presence_signals(_BOX)

        assert signal.fingerprint == "factory-presence:operator-slack-id"
        assert "no-slack" in signal.summary

    def test_with_no_chat_set_up_nobody_is_asked_for_a_slack_id(self) -> None:
        Operator.objects.create(gitlab_handle="no-slack")

        with patch.object(OwnerMessagingTransport, "chat_is_set_up", return_value=False):
            assert _presence_signals(_BOX) == []

    def test_an_unreadable_registry_raises_one_warning_and_keeps_the_instance_name_warning(self) -> None:
        with patch.object(OperatorManager, "admin_handles", side_effect=database_failure()):
            assert _presence_warnings({}) == [
                "factory-presence:instance-name",
                "factory-presence:operators-unreadable",
            ]

    def test_the_operators_are_the_registrys_active_rows_with_the_owner_first(self) -> None:
        registry(OWNER, COLLEAGUE, inactive=("gone",))

        instance = FactoryInstance.of(DefaultOverlay().config)

        assert (instance.admins, instance.operators) == ((OWNER,), (OWNER, COLLEAGUE))
        assert instance.operator_keys == {OWNER, COLLEAGUE}

    def test_a_stale_factory_instance_operators_key_in_the_overlays_row_is_ignored(self) -> None:
        row = {**_BOX, "factory_instance_operators": ["someone.else"]}

        instance = FactoryInstance.of(_overlay(row).config)

        assert instance.operators == (OWNER,)
        assert _presence_warnings(row) == []

    @pytest.mark.parametrize(
        ("row", "warned"),
        [
            pytest.param(
                {"factory_instance_name": "kube-box", "slack_token_ref": "host-factory/slack"}, True, id="shared"
            ),
            pytest.param(
                {"factory_instance_name": "vm-box", "slack_token_ref": "host-factory/slack"}, False, id="owner"
            ),
            pytest.param(
                {"factory_instance_name": "kube-box", "slack_token_ref": "factory-kube-box/slack"}, False, id="own-bot"
            ),
        ],
    )
    def test_a_box_that_shares_the_unmarked_owners_slack_bot_is_warned(
        self, row: Mapping[str, object], *, warned: bool
    ) -> None:
        assert ("factory-presence:slack-shared" in _presence_warnings(row)) is warned

    def test_doctor_warns_a_box_that_shares_the_unmarked_owners_slack_bot(self) -> None:
        config = get_overlay(FACTORY_OVERLAY).config
        lines: list[str] = []
        with (
            patch.object(config, "factory_instance_name", "kube-box"),
            patch.object(config, "slack_token_ref", "host-factory/slack"),
        ):
            assert doctor_check(lines.append) is True
        with patch.object(config, "slack_token_ref", "host-factory/slack"):
            doctor_check(lines.append)

        assert len(lines) == 1
        assert lines[0].startswith("WARN  box 'kube-box' reads Slack through 'host-factory/slack'")

    @pytest.mark.parametrize(("named", "reported"), [("box-a", "box-a"), ("Not Valid", "")])
    def test_a_live_run_speaks_for_the_box_its_overlays_row_names(
        self, monkeypatch: pytest.MonkeyPatch, named: str, reported: str
    ) -> None:
        monkeypatch.setattr(get_overlay(FACTORY_OVERLAY).config, "factory_instance_name", named, raising=False)

        assert instance_name() == reported

    def test_one_function_reads_the_configured_box_name(self) -> None:
        readers = {
            f"{path.relative_to(_SRC)}": count
            for path in sorted(_SRC.rglob("*.py"))
            if (count := _reads_of_the_box_name(path.read_text(encoding="utf-8")))
        }

        assert readers == {"teatree/ticket_intake/factory_instance.py": 1}

    def test_a_second_read_is_seen_however_it_is_spelled(self) -> None:
        assert _reads_of_the_box_name(f"config.{_NAME_SETTING}\ngetattr(config, {_NAME_SETTING!r}, '')\n") == 2
