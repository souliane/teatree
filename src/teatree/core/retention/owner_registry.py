"""Configured Slack owner ids shared by stored-DM readers, and every registered person's."""

from teatree.core.models import ConfigSetting
from teatree.core.operator_auth.registered_slack_people import (
    registered_colleague_slack_ids,
    registered_operator_slack_ids,
)


def configured_slack_owner_ids() -> dict[str, str]:
    registry = ConfigSetting.objects.get_effective("overlays")
    if not isinstance(registry, dict):
        return {}
    return {
        overlay: block["slack_user_id"].strip()
        for overlay, block in registry.items()
        if isinstance(block, dict) and isinstance(block.get("slack_user_id"), str) and block["slack_user_id"].strip()
    }


def registered_person_ids() -> frozenset[str]:
    return registered_operator_slack_ids() | registered_colleague_slack_ids()


def dream_person_ids() -> frozenset[str]:
    """Every Slack id whose words the dream may read: the configured owners, registered admins and colleagues."""
    return frozenset(configured_slack_owner_ids().values()) | registered_person_ids()
