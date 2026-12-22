"""A person setting or clearing the preset override tells the admins once; the schedule moving tells them nothing."""

from pathlib import Path
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

import teatree
from teatree.core import mode_resolution
from teatree.core.modelkit.dm_channel_policy import DmChannel, classify
from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.models import Mode
from teatree.core.owner_dm import admin_post_contract
from teatree.core.owner_dm.admin_post_contract import AdminMessage
from teatree.loops import preset_transitions
from teatree.types import AdminCardKind

SRC = Path(teatree.__file__).parent


class TestAnOverrideChangeTellsTheAdmins(TestCase):
    def setUp(self) -> None:
        Mode.objects.get_or_create(name="first-customers")
        preset_transitions.apply_preset_transition(timezone.now())
        self.notify = self.enterContext(patch.object(preset_transitions, "notify_user"))

    def _notices(self) -> list[object]:
        preset_transitions.apply_preset_transition(timezone.now())
        return [
            call
            for call in self.notify.call_args_list
            if call.kwargs["idempotency_key"].startswith(AdminCardKind.PRESET_CHANGE)
        ]

    def test_setting_the_override_sends_one_short_line_naming_the_preset(self) -> None:
        mode_resolution.set_mode_override("first-customers", reason="first customer tickets")

        [call] = self._notices()
        assert call.args[0] == "Loops now follow the first-customers preset."
        assert admin_post_contract.problems(AdminMessage(channel="C0ADMIN", text=call.args[0])) == []
        assert call.kwargs["factory_wide"] is True
        assert call.kwargs["audience"] is NotifyAudience.ADMIN_ESCALATION
        key = call.kwargs["idempotency_key"]
        assert classify(audience=NotifyAudience.ADMIN_ESCALATION, idempotency_key=key) == DmChannel.PUSH
        assert len(self._notices()) == 1

    def test_clearing_the_override_sends_one_more_notice(self) -> None:
        mode_resolution.set_mode_override("first-customers", reason="first customer tickets")
        self._notices()
        self.notify.reset_mock()

        assert mode_resolution.clear_mode_override() is True

        assert len(self._notices()) == 1
        assert len(self._notices()) == 1

    def test_a_pass_with_no_override_change_sends_no_notice(self) -> None:
        assert self._notices() == []


def test_one_module_sends_the_preset_change_notice() -> None:
    senders = sorted(
        str(path.relative_to(SRC))
        for path in SRC.rglob("*.py")
        if "AdminCardKind.PRESET_CHANGE" in path.read_text(encoding="utf-8")
    )
    assert senders == ["loops/preset_transitions.py"]
