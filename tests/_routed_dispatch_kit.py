"""The fakes a routed ``run_agent`` dispatch test builds on: a scripted SDK session, route and skill seeding, a planned task.

A test file keeps only what it asserts on: which messages its harness streams and what its refusals look like.
"""

import contextlib
import itertools
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock, ToolUseBlock

from teatree.agents import harness_registry, skill_assurance, skill_injection
from teatree.agents.harness_registry import HarnessCapabilities, HarnessSpec, register_harness
from teatree.config.agent_spawn import AgentRouteCandidate
from teatree.core.models import Loop, Session, Task, Ticket
from teatree.core.models.plan_artifact import PlanArtifact
from teatree.core.models.types import AdequacySection, PlanAdequacy
from teatree.skill_support import index as skill_index
from tests._control_store import ControlStore, bound_control_store

OVERLAY = "t3-teatree"
PHASE = "debugging"
ROUTE_SKILL = "debug"
SDK_MODEL = "claude-opus-4-8"
SKILL_NAMES = (
    "ac-django",
    "ac-python",
    "debug",
    "fastapi",
    "rules",
    "architecture-design",
    "code",
    "code-review",
    "review",
    "interactive",
    "workspace",
    "systematic-debugging",
    "verification-before-completion",
)
_ticket_numbers = itertools.count(1)

type SdkMessage = AssistantMessage | ResultMessage


def tool_call_message() -> AssistantMessage:
    return AssistantMessage(content=[ToolUseBlock(id="t1", name="Read", input={})], model=SDK_MODEL)


def text_message(text: str) -> AssistantMessage:
    return AssistantMessage(content=[TextBlock(text=text)], model=SDK_MODEL)


def result_message(*, is_error: bool = False, result: str | None = None) -> ResultMessage:
    return ResultMessage(
        subtype="success",
        duration_ms=10,
        duration_api_ms=8,
        is_error=is_error,
        num_turns=1,
        session_id="",
        total_cost_usd=None,
        usage=None,
        result=result,
        model_usage=None,
    )


def finished_run(reply: str) -> list[SdkMessage]:
    return [tool_call_message(), text_message(reply), result_message()]


class ScriptedSession:
    def __init__(self, messages: Sequence[SdkMessage], prompts: list[str] | None = None) -> None:
        self.messages = messages
        self.prompts = [] if prompts is None else prompts

    async def query(self, prompt: str) -> None:
        self.prompts.append(prompt)

    async def receive_response(self) -> AsyncIterator[SdkMessage]:
        for message in self.messages:
            yield message

    async def interrupt(self) -> None:
        return None


class ScriptedHarness:
    def __init__(
        self,
        capabilities: HarnessCapabilities,
        messages: Sequence[SdkMessage],
        *,
        on_open: Callable[[object], None] | None = None,
        prompts: list[str] | None = None,
    ) -> None:
        self.capabilities = capabilities
        self.messages = messages
        self.on_open = on_open
        self.prompts = [] if prompts is None else prompts

    @contextlib.asynccontextmanager
    async def open(self, options: object) -> AsyncIterator[ScriptedSession]:
        if self.on_open is not None:
            self.on_open(options)
        yield ScriptedSession(self.messages, self.prompts)


def register_fake_harness(case: TestCase, spec: HarnessSpec) -> None:
    register_harness(spec)
    case.addCleanup(harness_registry._REGISTRY.pop, spec.name, None)


def register_lane(case: TestCase, name: str, capabilities: HarnessCapabilities) -> None:
    register_fake_harness(
        case,
        HarnessSpec(
            name=name,
            factory=lambda _context: ScriptedHarness(capabilities, []),
            capabilities=capabilities,
            allows_provider=False,
        ),
    )


def route_entries(route: Sequence[AgentRouteCandidate]) -> list[dict[str, str]]:
    return [{"harness": candidate.harness, "model": candidate.model} for candidate in route]


def declare_routes(store: ControlStore, routes: Mapping[str, Sequence[Mapping[str, str]]]) -> None:
    store.set_setting("agent_skill_models", routes)


def use_config_db(case: TestCase, routes: Mapping[str, Sequence[Mapping[str, str]]]) -> ControlStore:
    store = bound_control_store(case)
    declare_routes(store, routes)
    return store


def install_skill_root(case: TestCase) -> None:
    skill_root = Path(case.enterContext(TemporaryDirectory()))
    for name in SKILL_NAMES:
        skill = skill_root / name / "SKILL.md"
        skill.parent.mkdir()
        skill.write_text(f"# {name}\n", encoding="utf-8")
    case.enterContext(patch.object(skill_injection, "harness_skills_dirs", return_value=[skill_root]))
    case.enterContext(patch.object(skill_assurance, "harness_skills_dirs", return_value=[skill_root]))
    case.enterContext(patch.object(skill_index, "install_roots", return_value=[skill_root]))


def admit_route_fallback_loop() -> None:
    # each flush drops the migration-seeded loops, and the sweep refuses to run while none is admitted
    Loop.objects.create(
        name="route_fallback", script="src/teatree/loops/route_fallback/loop.py", delay_seconds=60, enabled=True
    )


def admit_dispatch_loop() -> None:
    Loop.objects.update_or_create(
        name="dispatch",
        defaults={"script": "src/teatree/loops/dispatch/loop.py", "delay_seconds": 60, "enabled": True},
    )


def new_planned_task(*, plan_text: str = "Routed dispatch") -> Task:
    ticket = Ticket.objects.create(
        issue_url=f"https://example.invalid/work_items/{next(_ticket_numbers)}",
        overlay=OVERLAY,
        short_description=plan_text,
    )
    PlanArtifact.record(
        ticket=ticket,
        plan_text=plan_text,
        recorded_by="tests",
        base_sha="c" * 40,
        adequacy=PlanAdequacy(
            design=AdequacySection(content="route candidates"),
            integration_seams=AdequacySection(none_reason="fixture has no external seams"),
            edge_cases=AdequacySection(none_reason="fixture has no additional cases"),
            test_strategy=AdequacySection(content="run the fake harness"),
            acceptance_criteria=AdequacySection(none_reason="fixture has no rubric"),
        ),
    )
    return Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase=PHASE)


def claimed(task: Task) -> Task:
    Task.objects.filter(pk=task.pk).update(status=Task.Status.CLAIMED)
    task.refresh_from_db()
    return task
