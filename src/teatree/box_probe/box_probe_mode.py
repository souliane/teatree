"""The deployment mode read back on the probe, with the forge bot entry's readability and the database's posture."""

from django.core.exceptions import ImproperlyConfigured
from django.db import DatabaseError

from teatree.box_probe.box_probe_rows import Row, State
from teatree.core.backend_factory import configured_messaging_from_overlay
from teatree.core.backend_registry import slack_owner_dm_only_pinned
from teatree.core.mode_resolution import resolve_active_mode
from teatree.core.overlay_loader import get_overlay
from teatree.deployment_mode import describe
from teatree.forge_credentials import ForgeTokenResolution, ForgeTokenState
from teatree.loops.enable_verdict import effective_verdicts
from teatree.seam_default.credentials import factory_bot_resolution

DEPLOYMENT_MODE_CHECK = "deployment_mode"


def _database_posture() -> str:
    try:
        verdicts = effective_verdicts()
        preset = resolve_active_mode().name
    except DatabaseError:
        return "the database posture is unreadable"
    messaging = "a messaging transport" if configured_messaging_from_overlay() else "no messaging transport"
    admitted = sum(verdict.admitted for verdict in verdicts)
    return f"preset {preset!r}, {admitted} of {len(verdicts)} loop(s) admitted, {messaging}"


def _slack_pin_problem() -> str:
    """Why a pinned Slack bot would say and hear nothing without an error of its own; ``""`` when nothing is wrong."""
    if not slack_owner_dm_only_pinned():
        return ""
    try:
        config = get_overlay().config
    except ImproperlyConfigured:
        return ""
    if config.messaging_backend != "slack":
        return ""
    if config.registry_value("slack_scope_profile") == "full":
        return "the Slack pin is on but the overlays registry stores slack_scope_profile=full, so no Slack bot is built"
    if not (config.slack_user_id and config.slack_dm_channel_id):
        return "the Slack pin is on but the owner's Slack user id or DM channel id is unset, so the bot admits nobody"
    return ""


def _forge_identity_problem(bot: ForgeTokenResolution) -> str:
    """Why the forge bot entry makes the mode red; ``""`` when it can be read, whichever identity it holds."""
    if bot.state is ForgeTokenState.UNREADABLE:
        return "the forge bot entry is unreadable, so the mode is not checked"
    return ""


def deployment_mode_row() -> Row:
    """Red where the mode or the forge bot entry cannot be read, or where the Slack pin silences the bot."""
    try:
        readings = describe()
    except ValueError as exc:
        return Row(DEPLOYMENT_MODE_CHECK, State.RED, str(exc))
    bot = factory_bot_resolution()
    detail = "; ".join([*(reading.render() for reading in readings), _database_posture()])
    if problem := _forge_identity_problem(bot) or _slack_pin_problem():
        return Row(DEPLOYMENT_MODE_CHECK, State.RED, f"{problem}; {detail}")
    return Row(DEPLOYMENT_MODE_CHECK, State.OK, detail)
