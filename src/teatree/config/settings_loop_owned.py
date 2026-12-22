"""One declaration base per loop, holding the settings only that loop reads.

B17 puts loop settings BELOW their loop in the cascade — a loop that is off makes its
own settings moot by construction — so which loop owns a key has to be the shape of the
config rather than a table someone keeps in step. The shape is the base a field sits in,
and the group label is the loop's own name, so a group and a loop can never come to
disagree about how they are spelled.

Membership is not a judgement call: :mod:`teatree.quality.loop_setting_ownership` derives
it from the read sites, and ``tests/quality/test_loop_settings_grouped_by_owning_loop.py``
fails when a base here and the source stop agreeing. A key read anywhere else as well —
``review_skill`` in reviewer dispatch — belongs to that concern and stays where it
is declared.

Split out of ``teatree.config.settings`` for the module-health LOC cap, and imported back
as declaration bases of ``UserSettings`` — see that module's docstring for why the groups
are inheritance bases rather than composed attributes.
"""

import logging
from dataclasses import dataclass
from typing import ClassVar

from teatree.config.declaration import SettingSpec, setting
from teatree.config.setting_parsers import _parse_strict_str

logger = logging.getLogger(__name__)
GITLAB_EVENTS_SUBSCRIPTION = "gitlab_events_subscription"


@dataclass
class _InboxLoopSettings:
    """The GitLab group-webhook pull — which Pub/Sub subscription the inbox loop drains."""

    GROUP_PATH: ClassVar[tuple[str, ...]] = ("Loops", "inbox")

    # The relay's pull subscription as ``projects/<project>/subscriptions/<name>``; empty is OFF (no job built).
    gitlab_events_subscription: str = setting(
        "",
        spec=SettingSpec(
            help=("Pub/Sub subscription the inbox loop pulls GitLab webhook events from; empty is off"),
            parse=_parse_strict_str,
            box_global=True,
        ),
    )


#: Every per-loop base, in the order its group renders under ``Loops``.
LOOP_OWNED_SETTING_BASES: tuple[type, ...] = (_InboxLoopSettings,)
