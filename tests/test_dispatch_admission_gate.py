# test-path: cross-cutting — a hooks/scripts gate module; no src/teatree/ mirror.
"""The interactive dispatch consults the admission governor.

The governor governed the headless population only: an ``Agent``/``Task``
dispatch from an orchestrator session was admitted unconditionally, so the two
agent populations summed unchecked. These cover the one hook arm that
closes it — the ``PreToolUse`` ``Agent``/``Task`` gate, the only interception
point a dispatch has — plus the never-lockout escapes it ships with.
"""

import json
import subprocess
import sys
from io import StringIO
from pathlib import Path

import pytest
from django.db import OperationalError

import hooks.scripts.dispatch_admission_gate as gate
import hooks.scripts.django_bootstrap as bootstrap
import hooks.scripts.hook_router as router
from hooks.scripts import gate_escape
from hooks.scripts.gate_result import GateSkipped
from teatree.core import dispatch_admission as core

_BRAKE = "load 58 at/over the 40 watermark on 8 core(s)"
_PLUGIN_ROOT = Path(router.__file__).resolve().parents[2]
#: Bound before the autouse stub replaces it, so the seam's own tests reach the real one.
_REAL_DENIED_REASON = gate._denied_reason


pytestmark = pytest.mark.usefixtures("admission_governor_admits")


def _braking(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """Make the governor brake, recording each call's ``apply_ceiling``."""
    seen: list[bool] = []

    def _reason(*, apply_ceiling: bool, session_id: str = "") -> str:
        seen.append(apply_ceiling)
        return _BRAKE

    monkeypatch.setattr(gate, "_denied_reason", _reason)
    return seen


_PROBE_EXPLODED = "probe exploded"


def _exploding_probe(*, apply_ceiling: bool, session_id: str = "") -> str:
    raise OperationalError(_PROBE_EXPLODED)


def _buggy_probe(*, apply_ceiling: bool, session_id: str = "") -> str:
    raise RuntimeError(_PROBE_EXPLODED)


def _agent_dispatch(prompt: str = "review the diff", **extra: object) -> dict:
    return {"tool_name": "Agent", "tool_input": {"prompt": prompt}, **extra}


class TestPreToolUseArm:
    def test_a_brake_denies_and_names_it(self, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
        _braking(monkeypatch)
        assert gate.handle_dispatch_admission(_agent_dispatch()) is True
        assert _BRAKE in capsys.readouterr().out

    def test_a_healthy_governor_allows(self) -> None:
        assert gate.handle_dispatch_admission(_agent_dispatch()) is False

    def test_a_non_dispatch_tool_is_untouched(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen = _braking(monkeypatch)
        assert gate.handle_dispatch_admission({"tool_name": "Bash", "tool_input": {"command": "ls"}}) is False
        assert seen == [], "the governor must not be probed for a non-dispatch tool"

    def test_the_task_tool_is_governed_too(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _braking(monkeypatch)
        assert gate.handle_dispatch_admission({"tool_name": "Task", "tool_input": {"prompt": "x"}}) is True

    def test_the_escape_token_allows_one_call(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen = _braking(monkeypatch)
        data = _agent_dispatch("[gate-escape:dispatch_admission: cold review is the merge blocker] review the diff")
        monkeypatch.setattr(gate_escape, "escape_allows", lambda event, gate_id: gate_id == "dispatch_admission")
        assert gate.handle_dispatch_admission(data) is False
        assert seen == [True], "the gate still measures pressure before the audit permits the action"

    def test_an_empty_escape_reason_does_not_allow(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _braking(monkeypatch)
        assert gate.handle_dispatch_admission(_agent_dispatch("[admission-ok: ] go")) is True

    def test_a_malformed_payload_is_still_governed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # A non-dict tool_input / non-str prompt carries no token, so it cannot
        # short-circuit — the governor is still asked.
        seen = _braking(monkeypatch)
        assert gate.handle_dispatch_admission({"tool_name": "Agent", "tool_input": "not-a-dict"}) is True
        assert gate.handle_dispatch_admission({"tool_name": "Agent", "tool_input": {"prompt": 7}}) is True
        assert seen == [True, True]

    def test_a_subagent_dispatch_skips_the_ceiling(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Its own lane already admitted it; re-clamping against a ceiling its own
        # claim is counted in would deadlock it against itself.
        seen = _braking(monkeypatch)
        gate.handle_dispatch_admission(_agent_dispatch(agent_id="a-123"))
        assert seen == [False]

    def test_a_main_agent_dispatch_applies_the_ceiling(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen = _braking(monkeypatch)
        gate.handle_dispatch_admission(_agent_dispatch())
        assert seen == [True]

    def test_the_dispatchs_session_reaches_the_seat_ledger(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # #4129: the seat is booked under the dispatching session, so a release can find it.
        seen: list[str] = []
        monkeypatch.setattr(
            gate,
            "_denied_reason",
            lambda *, apply_ceiling, session_id="": seen.append(session_id) or None,
        )
        gate.handle_dispatch_admission(_agent_dispatch(session_id="sess-4129"))
        assert seen == ["sess-4129"]

    def test_an_internal_error_fails_open(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(gate, "_denied_reason", _exploding_probe)
        assert gate.handle_dispatch_admission(_agent_dispatch()) is False


class TestRegistration:
    def test_the_dispatch_arm_is_registered(self) -> None:
        assert gate.handle_dispatch_admission in router._HANDLERS["PreToolUse"]

    def test_the_module_owns_no_task_list_arm(self) -> None:
        # The retired arm booked a seat per todo and braked one on box load;
        # a todo puts no agent on the box, so no such handler exists.
        assert [name for name in dir(gate) if name.endswith("_on_task_create")] == []


class TestDeniedReasonSeam:
    """The one place the hook reaches core — the seam every other test patches out."""

    def test_an_unbootstrappable_django_is_a_skipped_measurement_not_an_admit(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(bootstrap, "bootstrap_teatree_django", lambda: False)
        outcome = _REAL_DENIED_REASON(apply_ceiling=True)
        assert isinstance(outcome, GateSkipped)
        assert "cannot read the ORM control DB" in outcome.reason

    def test_it_forwards_the_ceiling_flag_to_core(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(bootstrap, "bootstrap_teatree_django", lambda: True)
        seen: list[bool] = []
        monkeypatch.setattr(
            core,
            "dispatch_admission_denied_reason",
            lambda *, apply_ceiling, session_id="": seen.append(apply_ceiling) or None,
        )
        assert _REAL_DENIED_REASON(apply_ceiling=False) is None
        assert seen == [False]


class TestAnUnmeasuredDispatchIsAnnouncedOnce:
    """Each test binds the real seam itself: the module-wide admit stub is applied after any fixture here."""

    def test_an_unbootstrappable_django_allows_with_one_skipped_note(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(gate, "_denied_reason", _REAL_DENIED_REASON)
        monkeypatch.setattr(bootstrap, "bootstrap_teatree_django", lambda: False)

        assert gate.handle_dispatch_admission(_agent_dispatch()) is False

        err = capsys.readouterr().err
        assert err.count("the dispatch admission gate did NOT validate this call") == 1
        assert "cannot read the ORM control DB" in err

    def test_an_operational_error_after_a_good_bootstrap_is_a_skipped_note_naming_it(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        def _unreadable(**_kwargs: object) -> str:
            raise OperationalError(_PROBE_EXPLODED)

        monkeypatch.setattr(gate, "_denied_reason", _REAL_DENIED_REASON)
        monkeypatch.setattr(bootstrap, "bootstrap_teatree_django", lambda: True)
        monkeypatch.setattr(core, "dispatch_admission_denied_reason", _unreadable)

        assert gate.handle_dispatch_admission(_agent_dispatch()) is False

        err = capsys.readouterr().err
        assert err.count("the dispatch admission gate did NOT validate this call") == 1
        assert f"OperationalError: {_PROBE_EXPLODED}" in err

    def test_a_measured_admit_is_silent(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(gate, "_denied_reason", _REAL_DENIED_REASON)
        monkeypatch.setattr(bootstrap, "bootstrap_teatree_django", lambda: True)
        monkeypatch.setattr(core, "dispatch_admission_denied_reason", lambda **_kwargs: None)

        assert gate.handle_dispatch_admission(_agent_dispatch()) is False

        assert capsys.readouterr().err == ""


class TestColdImport:
    def test_imports_with_stdlib_only_no_django(self) -> None:
        """The live hook is a bare ``python3`` subprocess with no Django configured."""
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import sys; sys.path.insert(0, sys.argv[1]); "
                    "from hooks.scripts import dispatch_admission_gate as g; "
                    "assert 'django' not in sys.modules, 'django imported at module top'; "
                    "assert not any(m == 'teatree' or m.startswith('teatree.') for m in sys.modules), "
                    "'teatree imported at module top'; "
                    "print(sorted(g.DISPATCH_TOOLS))"
                ),
                str(_PLUGIN_ROOT),
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
            env={"PATH": "/usr/bin:/bin"},
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "['Agent', 'Task']"


def test_orm_probe_error_is_an_audible_skip(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(gate, "_denied_reason", _exploding_probe)

    assert gate.handle_dispatch_admission(_agent_dispatch()) is False
    err = capsys.readouterr().err
    assert "SKIPPED" in err
    assert "OperationalError" in err


def test_a_probe_bug_outside_the_orm_failures_is_not_swallowed_by_the_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gate, "_denied_reason", _buggy_probe)

    with pytest.raises(RuntimeError, match=_PROBE_EXPLODED):
        gate.handle_dispatch_admission(_agent_dispatch())


def test_a_probe_bug_reaches_the_router_boundary_loudly_and_the_dispatch_is_allowed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(gate, "_denied_reason", _buggy_probe)
    monkeypatch.setitem(router._HANDLERS, "PreToolUse", [gate.handle_dispatch_admission])
    monkeypatch.setattr(sys, "argv", ["hook_router.py", "--event", "PreToolUse"])
    monkeypatch.setattr("sys.stdin", StringIO(json.dumps(_agent_dispatch())))

    assert router.main() is None

    captured = capsys.readouterr()
    assert "Traceback" in captured.err
    assert f"RuntimeError: {_PROBE_EXPLODED}" in captured.err
    assert captured.out == ""
