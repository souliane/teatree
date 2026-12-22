"""A run that writes in the owner's name is briefed with their voice file; with the file unreadable it does not run."""

import tempfile
from pathlib import Path
from unittest.mock import patch

from django.test import TestCase

from teatree.agents.prompt import build_system_context
from teatree.agents.runner import run_agent
from teatree.core.models import ConfigSetting, Session, Task, Ticket
from teatree.types import SkillMetadata
from tests.factories import planned_ticket

_VOICE = "Short sentences in the first person, and never an exclamation mark."


def _task(phase: str, *, role: Ticket.Role = Ticket.Role.AUTHOR) -> Task:
    ticket = Ticket.objects.create(role=role, state=Ticket.State.WORK_STARTED)
    return Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase=phase)


def _brief(task: Task) -> str:
    with (
        patch("teatree.agents.phase_blocks.plan_for_task", return_value=None),
        patch("teatree.agents.phase_blocks._green_proof_binding_lines", return_value=()),
    ):
        return build_system_context(task, skills=[])


class TestTheOwnersVoice(TestCase):
    def setUp(self) -> None:
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.voice = self.folder / "voice.md"
        self.voice.write_text(f"{_VOICE}\n", encoding="utf-8")

    def test_his_reply_a_merge_request_text_and_a_colleague_review_are_briefed_with_it(self) -> None:
        ConfigSetting.objects.set_value("owner_voice_file", str(self.voice))

        for task in (_task("answering"), _task("shipping"), _task("reviewing", role=Ticket.Role.REVIEWER)):
            assert _VOICE in _brief(task), task.phase

    def test_a_run_that_writes_nothing_in_his_name_is_not(self) -> None:
        ConfigSetting.objects.set_value("owner_voice_file", str(self.voice))

        for task in (_task("coding"), _task("reviewing"), _task("planning")):
            assert _VOICE not in _brief(task), task.phase

    def test_with_no_voice_file_set_no_voice_is_added(self) -> None:
        assert "THE OWNER'S VOICE" not in _brief(_task("answering"))

    def test_a_voice_file_that_cannot_be_read_stops_the_run_before_any_harness(self) -> None:
        ConfigSetting.objects.set_value("owner_voice_file", str(self.folder / "missing.md"))
        ticket = planned_ticket()
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="answering")

        with (
            patch("teatree.agents.runner.resolve_dispatch_harness", side_effect=AssertionError("harness resolved")),
            patch.object(Task, "renew_lease", lambda self, **_kw: None),
        ):
            attempt = run_agent(task, phase="answering", overlay_skill_metadata=SkillMetadata())

        assert "voice file" in attempt.error
        assert "missing.md" in attempt.error

    def test_an_empty_voice_file_stops_the_run_too(self) -> None:
        self.voice.write_text("\n", encoding="utf-8")
        ConfigSetting.objects.set_value("owner_voice_file", str(self.voice))
        ticket = planned_ticket()
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="shipping")

        with (
            patch("teatree.agents.runner.resolve_dispatch_harness", side_effect=AssertionError("harness resolved")),
            patch.object(Task, "renew_lease", lambda self, **_kw: None),
        ):
            attempt = run_agent(task, phase="shipping", overlay_skill_metadata=SkillMetadata())

        assert "is empty" in attempt.error
