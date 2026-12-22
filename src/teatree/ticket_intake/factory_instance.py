"""This box's name and operators on the shared intake backlog, and the health warnings while either is unusable."""

import logging
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Self

import typer
from django.apps import apps
from django.db import DatabaseError

from teatree.core.backend_factory import OwnerMessagingTransport
from teatree.core.factory.health_signal import HealthSignal
from teatree.core.intake.label_admission import payload_labels
from teatree.core.overlay import OverlayConfig
from teatree.core.overlay_loader import get_overlay
from teatree.operators.operator_handle import canonical_handle
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.secret_store.secret_registry import HOST_SLACK_REF
from teatree.types import RawAPIDict
from teatree.visibility import LABEL_SCOPE, stealth

if TYPE_CHECKING:
    from teatree.ops.models.operator import OperatorManager

logger = logging.getLogger(__name__)

PARK_LABEL = f"{LABEL_SCOPE}parked"
_VALID_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
_REGISTRY_PAGE = "/admin/ops/operator/"


def _operators() -> "OperatorManager":
    return apps.get_model("ops", "Operator").objects


def box_name(config: OverlayConfig) -> str:
    return str(getattr(config, "factory_instance_name", ""))


def valid_box_name(name: str) -> bool:
    return _VALID_NAME.fullmatch(name) is not None


def this_box(config: OverlayConfig | None = None) -> str:
    """This box's name, or empty while it is not a valid one."""
    name = box_name(config or get_overlay(FACTORY_OVERLAY).config)
    return name if valid_box_name(name) else ""


def unmarked_owner(config: OverlayConfig) -> str:
    return str(getattr(config, "factory_unmarked_owner", ""))


def box_markers(labels: Iterable[str]) -> frozenset[str]:
    return frozenset(label for label in labels if label.startswith(LABEL_SCOPE) and label != PARK_LABEL)


def with_box_label(labels: list[str], config: OverlayConfig | None = None) -> list[str]:
    """A label list naming a box already, as a smoke run routed to another box does, is left as it is."""
    name = box_name(config or get_overlay(FACTORY_OVERLAY).config)
    if stealth() or box_markers(labels) or not valid_box_name(name):
        return labels
    return [*labels, FactoryInstance.label_of(name)]


def owns(payload: RawAPIDict, config: OverlayConfig | None = None) -> bool:
    """A payload whose labels were not read is nobody's: the other box may have marked it."""
    if not isinstance(payload.get("labels"), list):
        return False
    config = config or get_overlay(FACTORY_OVERLAY).config
    name = box_name(config)
    if markers := box_markers(payload_labels(payload)):
        return valid_box_name(name) and markers == {FactoryInstance.label_of(name)}
    return stealth() or (valid_box_name(name) and name == unmarked_owner(config))


@dataclass(frozen=True, slots=True)
class FactoryInstance:
    name: str
    admins: tuple[str, ...]
    operators: tuple[str, ...]

    @classmethod
    def of(cls, config: OverlayConfig) -> Self:
        return cls(name=box_name(config), admins=_operators().admin_handles(), operators=_operators().active_handles())

    @property
    def operator_keys(self) -> frozenset[str]:
        return frozenset(canonical_handle(operator) for operator in self.operators)

    @property
    def valid(self) -> bool:
        return valid_box_name(self.name)

    @staticmethod
    def label_of(name: str) -> str:
        return f"{LABEL_SCOPE}{name}"

    @property
    def label(self) -> str:
        return self.label_of(self.name)


def _shared_slack(config: OverlayConfig) -> str:
    name, owner = box_name(config), unmarked_owner(config)
    if not valid_box_name(name) or name == owner or getattr(config, "slack_token_ref", "") != HOST_SLACK_REF:
        return ""
    return (
        f"box {name!r} reads Slack through {HOST_SLACK_REF!r}, the bot box {owner!r} answers on too, "
        "so both take the same messages; give this box its own slack_token_ref and slack_dm_channel_id"
    )


def doctor_check(echo: Callable[[str], object] = typer.echo) -> bool:
    if shared := _shared_slack(get_overlay(FACTORY_OVERLAY).config):
        echo(f"WARN  {shared}")
    return True


def _warning(fingerprint: str, summary: str) -> HealthSignal:
    return HealthSignal(
        fingerprint=f"factory-presence:{fingerprint}",
        severity="warning",
        kind="factory-presence",
        overlay=FACTORY_OVERLAY,
        summary=summary,
    )


def health_signals(config: OverlayConfig) -> list[HealthSignal]:
    signals: list[HealthSignal] = []
    if not valid_box_name(name := box_name(config)) and not stealth():
        signals.append(
            _warning(
                "instance-name",
                f"factory_instance_name {name!r} is not a box name (1-40 of a-z, 0-9, -), so this box "
                "marks nothing and owns no merge request or issue; set it in the t3-teatree overlays registry row",
            )
        )
    elif shared := _shared_slack(config):
        signals.append(_warning("slack-shared", shared))
    try:
        admins, missing_slack_ids = _operators().admin_handles(), _operators().missing_slack_ids()
    except DatabaseError:
        logger.warning("factory presence: the operator registry cannot be read", exc_info=True)
        signals.append(
            _warning(
                "operators-unreadable",
                "the operator registry cannot be read, so intake claims no issue until it can",
            )
        )
        return signals
    if not admins:
        signals.append(
            _warning(
                "operators",
                f"the operator registry ({_REGISTRY_PAGE}) has no active admin, so an unassigned issue stays "
                "unassigned; give one operator the admin role there",
            )
        )
    if missing_slack_ids and OwnerMessagingTransport.chat_is_set_up():
        signals.append(
            _warning(
                "operator-slack-id",
                f"active operators without a Slack id: {', '.join(missing_slack_ids)}; add it at {_REGISTRY_PAGE}",
            )
        )
    return signals
