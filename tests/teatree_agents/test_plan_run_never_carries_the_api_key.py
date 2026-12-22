"""A plan run starts with the worker's API key blanked, and a refused key is set aside without touching the plan.

The real SDK launches a scripted ``claude`` child that writes down the two credential variables it was handed.
"""

import json
import os
from collections.abc import Mapping, Sequence
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import ClassVar
from unittest.mock import patch

from django.test import TransactionTestCase
from django.utils import timezone

from teatree.agents.credential_policy import PAID_LANE_ROUTE
from teatree.agents.skill_routing import RouteAvailabilityScope, clear_route_availability_cache, route_availability
from teatree.config.agent_spawn import AgentRouteCandidate
from teatree.core.models import AnthropicTokenUsage, ConfigSetting, Task, TaskAttempt, UsageWindowState
from teatree.core.tasks import execute_task
from tests._fake_claude_cli_kit import harness_spawning, installed_fake_claude_cli
from tests._routed_dispatch_kit import (
    OVERLAY,
    PHASE,
    ROUTE_SKILL,
    admit_dispatch_loop,
    admit_route_fallback_loop,
    install_skill_root,
    new_planned_task,
    use_config_db,
)

KEY_VAR = "ANTHROPIC_API_KEY"
PLAN_VAR = "CLAUDE_CODE_OAUTH_TOKEN"
WORKER_KEY = "worker-held-key"
PLAN_LOGIN = "plan-login"
STORED_KEY = "anthropic/test-account/api-key"
STORED_KEY_VALUE = "pool-held-key"
REFUSAL = "The key was not accepted."
ROUTED_MODEL = "claude-opus-5-5"

_CLI_BODY = r"""
import json
import os
import sys
from pathlib import Path


def emit(message):
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def result(**fields):
    base = {"type": "result", "subtype": "success", "duration_ms": 1, "duration_api_ms": 1, "is_error": False,
            "num_turns": 1, "session_id": "s", "total_cost_usd": 0.0, "usage": {}}
    emit({**base, **fields})


for raw in sys.stdin:
    message = json.loads(raw)
    if message["type"] == "control_request":
        reply = {"subtype": "success", "request_id": message["request_id"], "response": {}}
        emit({"type": "control_response", "response": reply})
    elif message["type"] == "user":
        seen = {name: os.environ.get(name) for name in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN")}
        Path(SCRIPT["seen"]).write_text(json.dumps(seen))
        if SCRIPT["refused_with"] and SCRIPT["refused_key"] in (None, os.environ.get("ANTHROPIC_API_KEY")):
            result(is_error=True, api_error_status=SCRIPT["refused_with"], result=SCRIPT["refusal"])
        else:
            block = {"type": "text", "text": SCRIPT["reply"]}
            emit({"type": "assistant", "session_id": "s",
                  "message": {"role": "assistant", "model": "m", "content": [block]}})
            result(result=SCRIPT["reply"])
"""


# TransactionTestCase: execute_task samples usage on a worker thread that a TestCase transaction locks out
class PlanRunCase(TransactionTestCase):
    databases: ClassVar[set[str]] = {"default"}
    routes: ClassVar[Mapping[str, Sequence[Mapping[str, str]]]] = {}
    provider: ClassVar[str] = "subscription_then_api_key"
    pool: ClassVar[Mapping[str, str]] = {STORED_KEY: STORED_KEY_VALUE}

    def setUp(self) -> None:
        use_config_db(self, self.routes)
        install_skill_root(self)
        admit_dispatch_loop()
        if self.routes:
            admit_route_fallback_loop()
            clear_route_availability_cache()
            self.addCleanup(clear_route_availability_cache)
        ConfigSetting.objects.set_value("agent_harness_provider", self.provider)
        ConfigSetting.objects.set_value("anthropic_api_key_pass_paths", list(self.pool))
        self.enterContext(patch.dict(os.environ, {KEY_VAR: WORKER_KEY, PLAN_VAR: PLAN_LOGIN}))
        self.enterContext(patch("teatree.llm.credentials.read_pass", side_effect=self.pool.get))
        self.task = new_planned_task()

    def run_child(self, *, refused_with: int = 0, refused_key: str | None = None) -> dict[str, str | None]:
        with TemporaryDirectory() as directory:
            seen = Path(directory) / "seen.json"
            script = {
                "seen": str(seen),
                "refused_with": refused_with,
                "refused_key": refused_key,
                "refusal": REFUSAL,
                "reply": '{"summary": "Done"}',
            }
            with (
                installed_fake_claude_cli(Path(directory), f"SCRIPT = {script!r}\n{_CLI_BODY}") as cli,
                harness_spawning(cli),
            ):
                execute_task.func(self.task.pk, PHASE)
            return json.loads(seen.read_text(encoding="utf-8"))

    def spend_the_plan(self) -> UsageWindowState:
        return UsageWindowState.record_limit(
            lane=TaskAttempt.Lane.SUBSCRIPTION,
            cause="subscription_session",
            resets_at=timezone.now() + timedelta(hours=5),
        )

    def assert_the_task_waits_for_the_plan_with_the_key_set_aside(self, window: UsageWindowState) -> None:
        task = Task.objects.get(pk=self.task.pk)
        assert task.status == Task.Status.PENDING
        assert task.not_before == window.resets_at
        assert AnthropicTokenUsage.objects.get(pass_path=STORED_KEY).is_exhausted
        assert UsageWindowState.objects.active_for_lane(TaskAttempt.Lane.SUBSCRIPTION) == window
        assert UsageWindowState.objects.active_for_lane(TaskAttempt.Lane.METERED) is None


class TestTheChildEnvOfARun(PlanRunCase):
    def test_a_plan_run_sees_the_api_key_blanked_and_the_plan_login_set(self) -> None:
        seen = self.run_child()

        assert seen == {KEY_VAR: "", PLAN_VAR: PLAN_LOGIN}

    def test_an_api_key_run_carries_the_pool_key_over_the_worker_key_once_the_plan_is_spent(self) -> None:
        self.spend_the_plan()

        seen = self.run_child()

        assert seen == {KEY_VAR: STORED_KEY_VALUE, PLAN_VAR: ""}


class TestARefusedKey(PlanRunCase):
    def test_the_key_is_recorded_and_the_task_waits_for_the_plan_instead_of_failing(self) -> None:
        window = self.spend_the_plan()

        self.run_child(refused_with=401)

        self.assert_the_task_waits_for_the_plan_with_the_key_set_aside(window)

    def test_the_plan_runs_again_once_it_resets_whatever_became_of_the_key(self) -> None:
        window = self.spend_the_plan()
        self.run_child(refused_with=401)
        window.clear(timezone.now())
        Task.objects.filter(pk=self.task.pk).update(status=Task.Status.PENDING, not_before=None)

        seen = self.run_child()

        assert seen == {KEY_VAR: "", PLAN_VAR: PLAN_LOGIN}
        assert TaskAttempt.objects.filter(task=self.task).order_by("pk").last().lane == TaskAttempt.Lane.SUBSCRIPTION


class TestARefusedKeyOnARoutedRun(PlanRunCase):
    routes: ClassVar[Mapping[str, Sequence[Mapping[str, str]]]] = {
        ROUTE_SKILL: [{"harness": "claude_sdk", "model": ROUTED_MODEL}]
    }

    def test_the_key_is_set_aside_and_the_route_the_plan_rides_is_not_held(self) -> None:
        window = self.spend_the_plan()

        self.run_child(refused_with=401)

        self.assert_the_task_waits_for_the_plan_with_the_key_set_aside(window)
        attempt = TaskAttempt.objects.get(task=self.task, route_source_skill=PAID_LANE_ROUTE)
        assert attempt.route_candidate_index == 0
        for provider in (None, "api_key"):
            route = AgentRouteCandidate("claude_sdk", ROUTED_MODEL, provider)
            assert not route_availability(
                RouteAvailabilityScope(OVERLAY, PHASE), route, lambda: None, preview=True
            ).held, provider


DEAD_KEY = "anthropic/dead-account/api-key"
DEAD_KEY_VALUE = "dead-key"


class TestARefusedKeyUnderTheApiKeyProvider(PlanRunCase):
    provider: ClassVar[str] = "api_key"
    pool: ClassVar[Mapping[str, str]] = {DEAD_KEY: DEAD_KEY_VALUE, STORED_KEY: STORED_KEY_VALUE}

    def test_the_dead_key_is_set_aside_and_the_next_pool_key_signs_the_retry(self) -> None:
        os.environ[PLAN_VAR] = ""
        refused = self.run_child(refused_with=401, refused_key=DEAD_KEY_VALUE)

        assert refused[KEY_VAR] == DEAD_KEY_VALUE
        assert Task.objects.get(pk=self.task.pk).status == Task.Status.PENDING
        assert AnthropicTokenUsage.objects.get(pass_path=DEAD_KEY).is_exhausted

        seen = self.run_child(refused_with=401, refused_key=DEAD_KEY_VALUE)

        assert seen == {KEY_VAR: STORED_KEY_VALUE, PLAN_VAR: ""}
        signed = AnthropicTokenUsage.objects.get(pass_path=STORED_KEY)
        assert signed.is_fresh()
        assert not signed.is_exhausted
