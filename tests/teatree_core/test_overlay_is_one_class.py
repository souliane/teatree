"""An overlay is one class: its hooks are plain methods with core defaults, never facet objects."""

import ast
import re
from pathlib import Path

import pytest

from teatree.core.overlay import OverlayBase
from teatree.core.overlays.connectors import ConnectorHooks
from teatree.core.overlays.e2e import E2eHooks
from teatree.core.overlays.metadata import MetadataHooks
from teatree.core.overlays.optional_hooks import OptionalHooks
from teatree.core.overlays.provisioning import ProvisioningHooks
from teatree.core.overlays.review import ReviewHooks
from teatree.core.overlays.runtime import RuntimeHooks
from teatree.seam_default.overlay import DefaultOverlay
from tests._core_test_overlay import TeatreeOverlay

_FACETS = ("provisioning", "runtime", "e2e", "review", "connectors", "metadata")
_HOOK_CLASSES = (ProvisioningHooks, RuntimeHooks, E2eHooks, ReviewHooks, ConnectorHooks, MetadataHooks, OptionalHooks)
_SRC = Path(__file__).resolve().parents[2] / "src" / "teatree"
_OVERLAY_RECEIVER = re.compile(
    r"^(overlay|ov|registered|backend\.overlay|self\.overlay|get_overlay.*|get_all_overlays.*)$"
)


class _OneHookOverlay(OverlayBase):
    def get_repos(self) -> list[str]:
        return ["only"]

    def get_provision_steps(self, worktree: object) -> list:
        return []

    def test_command(self, worktree: object) -> list[str]:
        return ["pytest"]


def test_the_base_has_no_facet_attribute() -> None:
    assert [facet for facet in _FACETS if hasattr(OverlayBase, facet)] == []


@pytest.mark.parametrize("overlay_cls", [DefaultOverlay, TeatreeOverlay, _OneHookOverlay])
def test_an_instance_has_no_facet_attribute_either(overlay_cls: type[OverlayBase]) -> None:
    overlay = overlay_cls()

    assert [facet for facet in _FACETS if hasattr(overlay, facet)] == []


def test_a_hook_has_one_home() -> None:
    owners: dict[str, list[str]] = {}
    for hooks in _HOOK_CLASSES:
        for name in vars(hooks):
            if not name.startswith("_"):
                owners.setdefault(name, []).append(hooks.__name__)

    assert {name: homes for name, homes in owners.items() if len(homes) > 1} == {}


def test_an_overlay_overriding_one_hook_gets_every_other_default() -> None:
    overlay = _OneHookOverlay()

    assert overlay.test_command(object()) == ["pytest"]
    assert overlay.env_extra(object()) == {}
    assert overlay.untrusted_text is None


def test_a_hook_only_the_factory_overlay_answers_defaults_to_none_elsewhere() -> None:
    assert DefaultOverlay().untrusted_text is not None
    assert TeatreeOverlay().untrusted_text is None


def test_two_overlay_instances_never_share_config() -> None:
    first, second = DefaultOverlay(), DefaultOverlay()

    first.config.privacy_trusted_slack_channels = ["elsewhere"]

    assert second.config.privacy_trusted_slack_channels != ["elsewhere"]


def test_the_factory_config_declares_every_setting_its_settings_module_carries() -> None:
    undeclared = {name for name in DefaultOverlay().config.model_extra or {} if not name.startswith("_")}

    assert undeclared == set()


def test_no_source_reads_a_hook_through_a_facet_attribute() -> None:
    offenders: list[str] = []
    for path in sorted(_SRC.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            if (
                isinstance(node, ast.Attribute)
                and node.attr in _FACETS
                and _OVERLAY_RECEIVER.match(ast.unparse(node.value))
            ):
                offenders.append(f"{path.relative_to(_SRC)}:{node.lineno}")

    assert offenders == []
