"""At a preset switch the admins get one Slack message listing the loops that differ from the preset.

A person setting the override is also told once, as the preset-change notice; the
two are told apart by the notice's own key, so each is counted on its own.
"""

import datetime as dt
from unittest.mock import Mock, patch

from django.test import TestCase, override_settings

from teatree.core.backend_protocols import MessagingBackend
from teatree.core.models import ConfigSetting, Loop, Mode, ModeOverride
from teatree.core.notify import notify_user
from teatree.loops.preset_transitions import apply_preset_transition
from teatree.types import AdminCardKind


@override_settings(USE_TZ=True, TIME_ZONE="UTC")
class PresetSwitchMessageTest(TestCase):
    NOW = dt.datetime(2026, 11, 2, 10, tzinfo=dt.UTC)

    def setUp(self) -> None:
        Loop.objects.all().delete()
        ModeOverride.objects.all().delete()
        ConfigSetting.objects.all().delete()
        Loop.objects.create(name="review", script="loops/review.py", delay_seconds=60)
        Loop.objects.create(name="triage", script="loops/triage.py", delay_seconds=60)
        Mode.objects.update_or_create(name="present", defaults={"entries": {"review": True, "triage": True}})
        Mode.objects.update_or_create(name="off", defaults={"entries": {"review": False, "triage": False}})
        self.backend = Mock(spec=MessagingBackend)
        self.backend.open_dm.return_value = "D_EXAMPLE"
        self.backend.get_permalink.return_value = "https://example.test/message"
        self.backend.post_message.return_value = {"ok": True, "ts": "123.456"}
        self.notice_texts: list[str] = []

        def send(text: str, **kwargs: object) -> object:
            if str(kwargs["idempotency_key"]).startswith(AdminCardKind.PRESET_CHANGE):
                self.notice_texts.append(text)
            return notify_user(text, **kwargs, backend=self.backend, user_id="U_EXAMPLE", linkify=False)

        self.enterContext(patch("teatree.loops.preset_transitions.notify_user", side_effect=send))
        apply_preset_transition(self.NOW)  # stamps a box that has never been stamped
        self.backend.post_message.reset_mock()

    def _sent(self) -> list[str]:
        return [call.kwargs["text"] for call in self.backend.post_message.call_args_list]

    def posted(self) -> list[str]:
        """The messages that reached Slack, without the notice a person's override sends."""
        return [text for text in self._sent() if not self._is_notice(text)]

    def notices(self) -> list[str]:
        return [text for text in self._sent() if self._is_notice(text)]

    def _is_notice(self, text: str) -> bool:
        return any(notice in text for notice in self.notice_texts)

    def test_the_message_reaches_slack_once_and_names_the_loop_with_both_states(self) -> None:
        Loop.objects.set_manual_override("review", runs=True, reason="trial")
        ModeOverride.objects.set_override("off", reason="holiday")
        at = self.NOW + dt.timedelta(minutes=1)
        apply_preset_transition(at)
        apply_preset_transition(at)
        assert len(self.posted()) == 1
        assert "Loop preset → off" in self.posted()[0]
        assert "review: on now, the preset says off" in self.posted()[0]
        assert "triage" not in self.posted()[0]
        assert len(self.notices()) == 1

    def test_a_held_loop_is_listed_as_off_against_a_preset_that_says_on(self) -> None:
        Loop.objects.hold("review")
        ModeOverride.objects.set_override("present", reason="back at the desk")
        apply_preset_transition(self.NOW + dt.timedelta(minutes=1))
        assert len(self.posted()) == 1
        assert "review: off now, the preset says on" in self.posted()[0]

    def test_a_switch_where_nothing_differs_sends_no_message(self) -> None:
        ModeOverride.objects.set_override("off", reason="holiday")
        apply_preset_transition(self.NOW + dt.timedelta(minutes=1))
        assert self.posted() == []
        assert len(self.notices()) == 1
        assert self.notices()[0].endswith("Loops now follow the off preset.")

    def test_a_pass_with_no_switch_posts_nothing(self) -> None:
        Loop.objects.set_manual_override("review", runs=False, reason="noisy")
        apply_preset_transition(self.NOW + dt.timedelta(minutes=1))
        assert self.posted() == []
