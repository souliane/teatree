"""No dispatch may read the ``ConfigSetting`` override tier from inside the event loop.

Django refuses a synchronous ORM read from a thread that owns a running event loop
(``SynchronousOnlyOperation``), and the config resolver catches that refusal and resolves the
whole DB override tier as unreadable. So a settings read placed inside ``asyncio.run`` does not
fail the dispatch — it silently drops every operator override for that read, and the factory runs
to values nobody set.

The case here drives the REAL async frame (``run_agent`` → ``asyncio.run``) rather than asserting where a
call sits, because "the read happens synchronously" is only interesting as the observable it buys: the
override tier stays readable.
"""

import tempfile
from pathlib import Path
from unittest.mock import patch

from django.test import TestCase
from pydantic_ai.models.test import TestModel

import teatree.agents.runner as runner_mod
from teatree.agents.harness import PydanticAiHarness
from teatree.agents.runner import run_agent
from teatree.config.override_read_health import degraded_read_report
from teatree.core.models import Session, Task
from tests.factories import planned_ticket

_RESULT_ENVELOPE = '{"summary": "test summary", "files_modified": ["a.py"]}'


class TestADispatchLeavesTheOverrideTierReadable(TestCase):
    def setUp(self) -> None:
        self.ticket = planned_ticket()
        self.session = Session.objects.create(ticket=self.ticket, agent_id="agent-1")
        self.task = Task.objects.create(ticket=self.ticket, session=self.session, phase="coding")
        self.marker = Path(tempfile.mkdtemp()) / "config-read-degraded.json"
        self.addCleanup(lambda: self.marker.unlink(missing_ok=True))

    def test_running_a_dispatch_degrades_no_scope(self) -> None:
        harness = PydanticAiHarness(model=TestModel(custom_output_text=_RESULT_ENVELOPE))
        with (
            patch("teatree.config.override_read_health.marker_path", return_value=self.marker),
            patch.object(
                runner_mod,
                "resolve_dispatch_harness",
                return_value=runner_mod.DispatchHarness(harness=harness, name="fake_harness", provider=None),
            ),
            # The refusal check reads the drain in a worker thread, which cannot see this TestCase's rows.
            patch.object(runner_mod, "drain_reason_closing_connection", return_value=""),
        ):
            attempt = run_agent(self.task, phase="coding", overlay_skill_metadata={})
            report = degraded_read_report()

        assert attempt.exit_code == 0
        assert report is None, f"a config read reached an async frame, degrading {report and report.scopes}"
