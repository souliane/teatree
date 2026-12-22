"""Which of two deployments this instance is, and what that implies for the switches whose readers ask here.

``company``, the default: the instance has identities of its own and runs on shared infrastructure, and every switch
keeps the behaviour it has without this module. ``personal``: the instance acts as one person with that person's own
credentials, and the mode fills in each switch nobody set. This module is the one home of the mode and of the wired
switches; the designed rows, which no code reads, are a table in ``docs/blueprint/deployment.md``.

A value that is blank after stripping counts as unset, for the mode and for every switch. A default row takes the
mode's value only where it is unset, so a set value always wins. A floor row is on in ``personal`` whatever it says;
in ``company`` its set value is read as it is, so ``off`` is off.

A leaf: the entrypoint runs ``python -m teatree.deployment_mode check`` for every role before it starts anything. The
mode an instance recorded at its first init is compared with the setting here too (:func:`start_refusal`), by the
check of every role that reaches the control database (:mod:`teatree.deployment_mode_record`).
"""

import os
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import ClassVar

MODE_SETTING = "FACTORY_DEPLOYMENT_MODE"
SELF_IMPROVE_OBSERVE_SETTING = "FACTORY_SELF_IMPROVE_OBSERVE"
SELF_IMPROVE_FILE_SETTING = "FACTORY_SELF_IMPROVE_FILE"
SELF_IMPROVE_ACT_SETTING = "FACTORY_SELF_IMPROVE_ACT"
SLACK_OWNER_DM_ONLY_SETTING = "FACTORY_SLACK_OWNER_DM_ONLY"
AUTO_TICKETS_SETTING = "FACTORY_AUTO_TICKETS"
PERSONAL_ACTIONS_SETTING = "FACTORY_PERSONAL_ACTIONS"
#: What ``personal`` implies for the action list: the actions an instance acting as its person takes, asking for
#: review, posting colleague reviews and approving a colleague's merge request after a clean review included.
PERSONAL_ACTIONS = (
    "own_mr_replies,post_evidence,ticket_note,colleague_pr_review,colleague_approve,own_mr_merge,"
    "review_publish_live,review_request_post,review_request_resume_post"
)
DISABLED_LOOPS_SETTING = "FACTORY_DISABLED_LOOPS"
#: What ``personal`` implies for the loops a deploy holds off: the ones that start agent runs on their own schedule,
#: about teatree itself, which nobody asked for.
PERSONAL_DISABLED_LOOPS = "arch_review,backlog_sweep,docs_refresh,dogfood,dream,evals,news,smoke_short"
ON = "on"
OFF = "off"
#: The value of a list row that lists nothing.
NONE_LISTED = "none"
#: The value of a list row that explicitly allows every name.
ALL_LISTED = "all"
#: The admin verb that changes the recorded mode, run from the admin's pod before the setting itself changes.
CHANGE_VERB = "python -m teatree deployment_mode change"
#: What the admin does once the verb changed the record to ``{mode}``.
AFTER_CHANGE = f"now set {MODE_SETTING}={{mode}} in the instance's configuration, apply it and restart its roles"


class DeploymentMode(StrEnum):
    COMPANY = "company"
    PERSONAL = "personal"


DEFAULT_MODE = DeploymentMode.COMPANY


class RowKind(StrEnum):
    DEFAULT = "default"
    FLOOR = "floor"
    DIFFERENCE = "difference"


class Source(StrEnum):
    SET = "set"
    MODE = "mode"
    DEFAULT = "default"


@dataclass(frozen=True, slots=True)
class Reading:
    name: str
    value: str | None
    source: Source

    @property
    def shown(self) -> str:
        return f"{self.value or 'unset'} ({self.source})"

    @property
    def names(self) -> tuple[str, ...]:
        """What a list row holds, its ``none`` and ``all`` as written."""
        return tuple(name for part in (self.value or "").split(",") if (name := part.strip()))

    def render(self) -> str:
        return f"{self.name}={self.shown}"


@dataclass(frozen=True, slots=True)
class Switch:
    name: str
    #: The path under ``src/teatree`` of the one module that asks for this switch.
    reader: str
    kind: RowKind
    #: What ``personal`` implies; ``company`` leaves every wired switch unset, so it is not stored.
    personal: str | None

    def read(self, env: Mapping[str, str]) -> Reading:
        personal = current(env) is DeploymentMode.PERSONAL
        if value := env.get(self.name, "").strip():
            return Reading(self.name, self.personal if personal and self.kind is RowKind.FLOOR else value, Source.SET)
        if personal and self.personal is not None:
            return Reading(self.name, self.personal, Source.MODE)
        return Reading(self.name, None, Source.DEFAULT)

    def listed(self, env: Mapping[str, str]) -> tuple[str, ...]:
        """The names a list row holds, for a reader that knows its own members; unset and ``none`` hold none."""
        names = self.read(env).names
        return () if names == (NONE_LISTED,) else names


@dataclass(frozen=True, slots=True)
class Difference:
    name: str
    reader: str
    kind: ClassVar[RowKind] = RowKind.DIFFERENCE


DISABLED_LOOPS = Switch(DISABLED_LOOPS_SETTING, "boot/boot_converge.py", RowKind.DEFAULT, PERSONAL_DISABLED_LOOPS)

SWITCHES: dict[str, Switch | Difference] = {
    switch.name: switch
    for switch in (
        Switch(SELF_IMPROVE_OBSERVE_SETTING, "loops/self_improve_cycle.py", RowKind.DEFAULT, None),
        Switch(SELF_IMPROVE_FILE_SETTING, "loop/self_improve/actions.py", RowKind.DEFAULT, OFF),
        Switch(SELF_IMPROVE_ACT_SETTING, "core/models/ticket_start_record.py", RowKind.DEFAULT, OFF),
        Switch(SLACK_OWNER_DM_ONLY_SETTING, "core/backend_registry.py", RowKind.FLOOR, ON),
        Switch(AUTO_TICKETS_SETTING, "auto_tickets.py", RowKind.DEFAULT, None),
        Switch(PERSONAL_ACTIONS_SETTING, "personal_actions.py", RowKind.DEFAULT, PERSONAL_ACTIONS),
        DISABLED_LOOPS,
        Difference("one_account", "deployment_mode.py"),
        Difference("no_factory_name", "visibility.py"),
        Difference("colleague_approval", "seam_default/repos.py"),
        Difference("review_admission", "core/review/pr_open_state.py"),
        Difference("start_card", "ticket_intake/standing_start.py"),
        Difference("one_admin_caller", "user_secrets/personal_access.py"),
        Difference("one_github_login", "forge_identity/readers.py"),
    )
}


def _environment(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def current(env: Mapping[str, str] | None = None) -> DeploymentMode:
    declared = _environment(env).get(MODE_SETTING, "").strip()
    if not declared:
        return DEFAULT_MODE
    try:
        return DeploymentMode(declared)
    except ValueError:
        modes = ", ".join(mode.value for mode in DeploymentMode)
        msg = f"{MODE_SETTING}={declared!r} is not a deployment mode: {modes}"
        raise ValueError(msg) from None


def holds(difference: str, env: Mapping[str, str] | None = None, *, when_absent: bool = False) -> bool:
    """Hold when the difference is present, or absent if requested. An unreadable mode holds either guard."""
    if not isinstance(SWITCHES[difference], Difference):
        msg = f"{difference} is not a mode difference"
        raise TypeError(msg)
    try:
        present = current(env) is DeploymentMode.PERSONAL
    except ValueError:
        return True
    return present != when_absent


def is_personal(env: Mapping[str, str] | None = None) -> bool:
    return holds("one_account", env)


def is_company(env: Mapping[str, str] | None = None) -> bool:
    return not is_personal(env)


class CommitAccount(StrEnum):
    PERSON = "person"
    BOT = "bot"


def commit_account(env: Mapping[str, str] | None = None) -> CommitAccount:
    return CommitAccount.PERSON if is_personal(env) else CommitAccount.BOT


def start_refusal(recorded: DeploymentMode | None, env: Mapping[str, str] | None = None) -> str:
    """Why a role refuses to start against the mode recorded at first init; empty when it starts.

    Nothing recorded, or ``company`` recorded and the setting unset, starts as it always has.
    """
    environment = _environment(env)
    if recorded is None:
        return ""
    if not environment.get(MODE_SETTING, "").strip():
        if recorded is DeploymentMode.COMPANY:
            return ""
        return (
            f"this instance's control database records {MODE_SETTING}={recorded} and the setting is unset here: set "
            f"{MODE_SETTING}={recorded} in its configuration, or change the record first with `{CHANGE_VERB} company`"
        )
    try:
        declared = current(environment)
    except ValueError as exc:
        return str(exc)
    if declared is recorded:
        return ""
    return (
        f"{MODE_SETTING}={declared} here, but this instance's control database records {recorded}: set "
        f"{MODE_SETTING}={recorded}, or change the record first with `{CHANGE_VERB} {declared}`"
    )


def _row(name: str, kind: RowKind) -> Switch:
    switch = SWITCHES[name]
    if not isinstance(switch, Switch) or switch.kind is not kind:
        msg = f"{name} is a {switch.kind} row, not a {kind} row"
        raise TypeError(msg)
    return switch


def switch_value(name: str, env: Mapping[str, str] | None = None) -> str | None:
    """The value a default row has here: the one set, else the mode's; ``None`` is unset."""
    return _row(name, RowKind.DEFAULT).read(_environment(env)).value


def parse_listed[E: StrEnum](
    name: str, members: type[E], env: Mapping[str, str] | None = None, *, when_unset: frozenset[E] | None = None
) -> frozenset[E] | None:
    """Parse one setting snapshot. An unset row uses its caller default and an explicit all allows every member."""
    value = switch_value(name, env)
    if value is None:
        return when_unset
    names = list(Reading(name, value, Source.SET).names)
    if names == [ALL_LISTED]:
        return None
    if names == [NONE_LISTED]:
        return frozenset()
    try:
        return frozenset(members(part) for part in names)
    except ValueError:
        known = ", ".join([NONE_LISTED, ALL_LISTED, *members])
        msg = f"{name}={value!r}: expected a comma list of {known}"
        raise ValueError(msg) from None


def floor_on(name: str, env: Mapping[str, str] | None = None) -> bool:
    return _row(name, RowKind.FLOOR).read(_environment(env)).value not in {None, OFF}


def describe(env: Mapping[str, str] | None = None) -> tuple[Reading, ...]:
    """The mode and every wired switch, each with where its value comes from, for the readouts that show them."""
    environment = _environment(env)
    mode = Reading(
        MODE_SETTING, current(environment), Source.SET if environment.get(MODE_SETTING, "").strip() else Source.DEFAULT
    )
    return (mode, *(switch.read(environment) for switch in SWITCHES.values() if isinstance(switch, Switch)))


if __name__ == "__main__":
    from teatree.deployment_mode_cli import main

    raise SystemExit(main(lambda: (reading.render() for reading in describe())))
