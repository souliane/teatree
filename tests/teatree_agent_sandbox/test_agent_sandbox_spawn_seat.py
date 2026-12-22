"""A ``claude`` turn the worker starts outside a task run holds a seat, taken before its event loop starts."""

import ast
import asyncio
import tempfile
import time
from collections.abc import AsyncGenerator, Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path

import pytest
from claude_agent_sdk import AssistantMessage, ClaudeAgentOptions, TextBlock
from django.core.exceptions import SynchronousOnlyOperation
from django.test import TransactionTestCase
from django.utils import timezone

from teatree.agent_sandbox import dispatch, kube_api
from teatree.agent_sandbox.placement import LEASE_PREFIX, LEASE_SETTING, NoIdleSlotError, Seat
from teatree.agents import one_shot
from teatree.agents.agent_seat import worker_turn_seat
from teatree.agents.claude_cli_spawn import prepared_spawn
from teatree.agents.harness_registry import HarnessCapabilities
from teatree.agents.one_shot import OneShotSpec, run_one_shot_strict
from teatree.core.models import LoopLease
from teatree.deploy_roles import ROLE_SETTING
from tests._control_plane import enter_control_plane, measured_places

_SRC = Path(__file__).resolve().parents[2] / "src" / "teatree"
#: The one home that applies the agent sandbox to a ``claude`` child, and the overlay modules that implement it.
_SANDBOX_HOMES = {
    _SRC / "agents" / "claude_cli_spawn.py",
    _SRC / "seam_default" / "runtime_facet.py",
    _SRC / "agent_sandbox" / "dispatch.py",
    _SRC / "agent_sandbox" / "eval_slot.py",
}
#: The modules that open a ``claude`` SDK client themselves; each turn outside a task run takes its seat first.
_CLIENT_OPENERS = {
    _SRC / "agents" / "harness.py",
}
#: The modules that open a session on a harness: the one-shot turn, a task run's heartbeat, and the harness wrappers.
_HARNESS_OPENERS = {
    _SRC / "agents" / "one_shot.py",
    _SRC / "agents" / "runner_heartbeat.py",
    _SRC / "agents" / "compaction_guard.py",
    _SRC / "credential_dispatch.py",
}
_SEATED_ENTRIES = {
    _SRC / "agents" / "one_shot.py",
}


def _seat_owners() -> list[str]:
    live = LoopLease.objects.filter(name__startswith=LEASE_PREFIX, lease_expires_at__gt=timezone.now()).exclude(
        owner=""
    )
    return sorted(live.values_list("owner", flat=True))


async def _seat_inside_the_loop() -> str:
    await asyncio.sleep(0)
    with prepared_spawn(ClaudeAgentOptions(system_prompt="one answer")) as spawned:
        return spawned.env.get(LEASE_SETTING, "")


class _SpawningHarness:
    """Opens its session the way the CLI harness does: through ``prepared_spawn``, inside the turn's event loop."""

    capabilities = HarnessCapabilities(spawns_cli_child=True)

    def __init__(self) -> None:
        self.seat = ""

    @asynccontextmanager
    async def open(self, options: ClaudeAgentOptions) -> AsyncGenerator["_SpawningHarness"]:
        with prepared_spawn(options) as spawned:
            self.seat = spawned.env.get(LEASE_SETTING, "")
            yield self

    async def query(self, _prompt: str) -> None:
        return None

    async def receive_response(self) -> AsyncGenerator[AssistantMessage]:
        yield AssistantMessage(content=[TextBlock(text="answered")], model="m")


class TestATurnTheWorkerStartsOutsideARun(TransactionTestCase):
    @pytest.fixture(autouse=True)
    def _sandbox(self, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
        with tempfile.TemporaryDirectory(prefix="seat") as scratch:
            enter_control_plane(monkeypatch)
            measured_places(monkeypatch, 1)
            monkeypatch.setenv("FACTORY_AGENT_RUN_SOCKETS_DIR", str(Path(scratch) / "run-sockets"))
            monkeypatch.setenv("FACTORY_SRC_DIR", "/src")
            monkeypatch.setattr(kube_api.socket, "gethostname", lambda: "worker-pod")
            self.monkeypatch = monkeypatch
            self.scratch = Path(scratch)
            yield

    def test_a_one_shot_turn_runs_on_a_seat_inside_its_event_loop_and_hands_it_back(self) -> None:
        harness = _SpawningHarness()

        text = run_one_shot_strict("say it", OneShotSpec(system_prompt="answer"), harness=harness, child_env=dict)

        assert text == "answered"
        name, owner, _seconds = harness.seat.split()
        assert name == f"{LEASE_PREFIX}1"
        assert owner.startswith(dispatch.SPAWN_OWNER)
        assert _seat_owners() == []

    def test_the_seat_is_held_before_the_loop_and_read_inside_it_without_a_database_call(self) -> None:
        with worker_turn_seat(5):
            held = _seat_owners()
            seat = asyncio.run(_seat_inside_the_loop())

        assert held == [seat.split()[1]]
        assert _seat_owners() == []

    def test_a_seat_cannot_be_taken_inside_a_running_loop_which_is_why_it_is_taken_before_it(self) -> None:
        async def _taken_in_the_loop() -> None:
            await asyncio.sleep(0)
            with dispatch.SlotSeats.spawn(1.0):
                pass

        with pytest.raises(SynchronousOnlyOperation):
            asyncio.run(_taken_in_the_loop())

    def test_a_run_keeps_the_seat_it_was_promised_and_takes_no_second_one(self) -> None:
        scope = dispatch.RunScope(
            "tok", self.scratch / "run_context.json", seat=Seat(f"{LEASE_PREFIX}1", "task:7", 600)
        )

        with scope.entered(), worker_turn_seat(5):
            assert _seat_owners() == []
            assert asyncio.run(_seat_inside_the_loop()) == f"{LEASE_PREFIX}1 task:7 600"

    def test_the_turn_gets_only_the_time_left_after_its_seat_wait(self) -> None:
        granted: list[float] = []

        @contextmanager
        def _slow_seat(_wait_seconds: float) -> Iterator[None]:
            time.sleep(0.3)
            yield

        async def _turn(*_args: object, timeout_seconds: float) -> str:
            await asyncio.sleep(0)
            granted.append(timeout_seconds)
            return "answered"

        self.monkeypatch.setattr(one_shot, "worker_turn_seat", _slow_seat)
        self.monkeypatch.setattr(one_shot, "_run_turn", _turn)

        run_one_shot_strict(
            "say it",
            OneShotSpec(system_prompt="answer", timeout_seconds=5.0),
            harness=_SpawningHarness(),
            child_env=dict,
        )

        assert granted
        assert granted[0] <= 5.0 - 0.3

    def test_with_every_seat_busy_it_fails_within_the_callers_own_limit(self) -> None:
        assert dispatch.SlotSeats.promise(f"{dispatch.HOLD_OWNER}busy", lease_seconds=600)
        started = time.monotonic()

        with pytest.raises(NoIdleSlotError), worker_turn_seat(1.0):
            pass

        assert time.monotonic() - started < dispatch.SPAWN_WAIT_SECONDS
        assert _seat_owners() == [f"{dispatch.HOLD_OWNER}busy"]

    def test_no_seat_is_taken_outside_the_control_plane(self) -> None:
        self.monkeypatch.delenv(ROLE_SETTING)

        with worker_turn_seat(5):
            assert _seat_owners() == []
            assert asyncio.run(_seat_inside_the_loop()) == ""


def _calls(path: Path, name: str) -> bool:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return any(
        isinstance(node, ast.Call)
        and (
            (isinstance(node.func, ast.Attribute) and node.func.attr == name)
            or (isinstance(node.func, ast.Name) and node.func.id == name)
        )
        for node in ast.walk(tree)
    )


def test_every_claude_child_is_sandboxed_only_through_prepared_spawn() -> None:
    callers = {path for path in _SRC.rglob("*.py") if _calls(path, "sandboxed_options")}

    assert callers - _SANDBOX_HOMES == set(), "start a claude child through prepared_spawn"
    assert _SRC / "agents" / "claude_cli_spawn.py" in callers


def _opens_a_harness(path: Path) -> bool:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "open":
            owner = node.func.value
            name = owner.attr if isinstance(owner, ast.Attribute) else getattr(owner, "id", "")
            if "harness" in name.lower() or (isinstance(owner, ast.Call) and _calls_build(owner)):
                return True
    return False


def _calls_build(call: ast.Call) -> bool:
    return isinstance(call.func, ast.Attribute) and call.func.attr == "build"


def test_every_module_opening_a_harness_session_is_known() -> None:
    openers = {path for path in _SRC.rglob("*.py") if _opens_a_harness(path)}

    assert openers == _HARNESS_OPENERS, "a turn outside a task run must go through one_shot, which takes its seat"


def test_every_module_opening_a_claude_client_is_known_and_each_entry_takes_its_seat_first() -> None:
    openers = {path for path in _SRC.rglob("*.py") if _calls(path, "ClaudeSDKClient")}

    assert openers == _CLIENT_OPENERS, "a new claude client must take its seat with worker_turn_seat first"
    assert {path for path in _SEATED_ENTRIES if not _calls(path, "worker_turn_seat")} == set()
