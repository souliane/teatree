"""The seam every hook invokes ``t3`` through — the cwd guarantee and its postures.

The behaviour half of the guard; the static half is
``tests/conformance/test_hook_t3_invocation_seam.py``, which fails when a hook
resolves or spawns ``t3`` without coming through here. Both are needed: the
conformance lane proves every call site ARRIVES at the seam, and these tests prove
arriving is worth something.

The property under test is one sentence: a hook subprocess must not inherit the
harness session directory, because the containerized ``t3`` refuses a directory it
cannot see from inside the container and a gate that fails CLOSED turns that
refusal into a DENY on correct work.
"""

import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from hooks.scripts import t3_invocation


def _completed() -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["t3"], returncode=0, stdout="", stderr="")


class TestCheckoutRoot:
    def test_it_resolves_the_checkout_holding_this_hook_package(self) -> None:
        root = t3_invocation.hook_checkout_root()
        assert root is not None
        assert (root / "hooks" / "scripts" / "t3_invocation.py").is_file()

    def test_the_invocation_cwd_is_that_root(self) -> None:
        assert t3_invocation.t3_invocation_cwd() == str(t3_invocation.hook_checkout_root())

    def test_a_broken_layout_is_announced_not_silent(self, tmp_path, capsys) -> None:
        """Fail LOUD, never closed: the call still proceeds, but the degradation is named."""
        with patch.object(t3_invocation, "__file__", str(tmp_path / "stray.py")):
            assert t3_invocation.hook_checkout_root() is None
            assert t3_invocation.t3_invocation_cwd() is None
        assert "could not locate its own checkout" in capsys.readouterr().err


class TestArgvResolution:
    def test_it_builds_the_argv_from_the_resolved_binary(self) -> None:
        with patch.object(t3_invocation.shutil, "which", return_value="/usr/local/bin/t3"):
            assert t3_invocation.t3_argv("tool", "validate-mr") == ["/usr/local/bin/t3", "tool", "validate-mr"]
            assert t3_invocation.t3_available() is True

    def test_an_absent_binary_yields_no_argv(self) -> None:
        with patch.object(t3_invocation.shutil, "which", return_value=None):
            assert t3_invocation.t3_argv("tool", "validate-mr") is None
            assert t3_invocation.t3_available() is False


class TestRunPinsTheCwd:
    def test_it_pins_the_checkout_root_by_default(self) -> None:
        with patch("subprocess.run", return_value=_completed()) as run:
            t3_invocation.run_t3(["t3", "tool", "validate-mr"], timeout=9)
        assert run.call_args.kwargs["cwd"] == str(t3_invocation.hook_checkout_root())

    def test_it_never_inherits_the_callers_directory(self, tmp_path, monkeypatch) -> None:
        monkeypatch.chdir(tmp_path)
        with patch("subprocess.run", return_value=_completed()) as run:
            t3_invocation.run_t3(["t3", "loop", "status"], timeout=9)
        assert Path(run.call_args.kwargs["cwd"]).resolve() != tmp_path.resolve()

    def test_an_explicit_cwd_wins(self, tmp_path) -> None:
        with patch("subprocess.run", return_value=_completed()) as run:
            t3_invocation.run_t3(["t3", "tool", "diff-coverage"], timeout=9, cwd=tmp_path)
        assert run.call_args.kwargs["cwd"] == str(tmp_path)

    def test_it_fixes_the_house_posture_so_call_sites_cannot_drift(self) -> None:
        with patch("subprocess.run", return_value=_completed()) as run:
            t3_invocation.run_t3(["t3", "tool", "ai-sig-scan", "-"], timeout=9, stdin_text="body")
        kwargs = run.call_args.kwargs
        assert (kwargs["capture_output"], kwargs["text"], kwargs["check"]) == (True, True, False)
        assert (kwargs["timeout"], kwargs["input"]) == (9, "body")


class TestDetachedSpawnPinsTheCwd:
    @pytest.fixture(autouse=True)
    def _stub_the_prover(self):
        # Patching Popen alone leaves the prover live, and subprocess.run BUILDS a Popen.
        with patch.object(t3_invocation, "container_path", return_value=None):
            yield

    def test_it_pins_the_checkout_root(self) -> None:
        with patch("subprocess.Popen") as popen:
            t3_invocation.spawn_t3_detached(["t3", "tool", "validate-mr"])
        assert popen.call_args.kwargs["cwd"] == str(t3_invocation.hook_checkout_root())

    def test_it_detaches_so_a_slow_call_never_holds_the_hook_open(self) -> None:
        with patch("subprocess.Popen") as popen:
            t3_invocation.spawn_t3_detached(["t3", "tool", "validate-mr"])
        kwargs = popen.call_args.kwargs
        assert kwargs["start_new_session"] is True
        assert kwargs["stdin"] == kwargs["stdout"] == kwargs["stderr"] == subprocess.DEVNULL


class TestTheInvocationCwdCrossesTheBoundary:
    """Pinning a cwd is worthless if the entry point then refuses that very cwd.

    The containerized ``t3`` translates the host cwd against a fixed table of
    worktree roots and refuses a checkout absent from it — the hook package's own
    checkout among them, which the container may nevertheless mount 1:1. The seam
    hands over ``FACTORY_INVOCATION_CWD``, the escape the refusal itself names, and
    only for a directory a mount PROVES reachable.
    """

    def test_a_provably_reachable_cwd_is_declared_to_the_entry_point(self) -> None:
        with patch.object(t3_invocation, "container_path", return_value="/mnt/checkout"):
            env = t3_invocation.t3_invocation_env("/mnt/checkout")
        assert env is not None
        assert env["FACTORY_INVOCATION_CWD"] == "/mnt/checkout"

    def test_an_unprovable_cwd_stays_refused(self) -> None:
        """No proof, no escape — the seam declares nothing the prover would not vouch for.

        This controls the SEAM's wiring, not the prover: it patches ``container_path``.
        The prover's own anti-vacuity controls live in ``tests/test_container_visibility.py``.
        """
        with patch.object(t3_invocation, "container_path", return_value=None):
            assert t3_invocation.t3_invocation_env("/nowhere/invisible") is None

    def test_it_declares_the_path_the_container_reaches_not_the_host_spelling(self) -> None:
        with patch.object(t3_invocation, "container_path", return_value="/mnt/physical"):
            env = t3_invocation.t3_invocation_env("/mnt/logical")
        assert env is not None
        assert env["FACTORY_INVOCATION_CWD"] == "/mnt/physical"

    def test_it_keeps_the_rest_of_the_environment(self, monkeypatch) -> None:
        monkeypatch.setenv("T3_SENTINEL", "kept")
        with patch.object(t3_invocation, "container_path", return_value="/mnt/checkout"):
            env = t3_invocation.t3_invocation_env("/mnt/checkout")
        assert env is not None
        assert env["T3_SENTINEL"] == "kept"

    def test_an_unresolvable_checkout_declares_nothing(self) -> None:
        assert t3_invocation.t3_invocation_env(None) is None

    def test_run_hands_the_declaration_to_the_cli(self) -> None:
        with (
            patch.object(t3_invocation, "container_path", return_value="/mnt/checkout"),
            patch("subprocess.run", return_value=_completed()) as run,
        ):
            t3_invocation.run_t3(["t3", "tool", "ai-sig-scan", "-"], timeout=9)
        assert run.call_args.kwargs["env"]["FACTORY_INVOCATION_CWD"] == "/mnt/checkout"

    def test_run_inherits_the_environment_when_nothing_is_proven(self) -> None:
        with (
            patch.object(t3_invocation, "container_path", return_value=None),
            patch("subprocess.run", return_value=_completed()) as run,
        ):
            t3_invocation.run_t3(["t3", "tool", "ai-sig-scan", "-"], timeout=9)
        assert run.call_args.kwargs["env"] is None

    def test_an_explicit_cwd_is_the_one_declared(self, tmp_path) -> None:
        with (
            patch.object(t3_invocation, "container_path", return_value=str(tmp_path)) as prove,
            patch("subprocess.run", return_value=_completed()),
        ):
            t3_invocation.run_t3(["t3", "tool", "diff-coverage"], timeout=9, cwd=tmp_path)
        assert prove.call_args.args[0] == Path(tmp_path)

    def test_the_detached_spawn_declares_it_too(self) -> None:
        with (
            patch.object(t3_invocation, "container_path", return_value="/mnt/checkout"),
            patch("subprocess.Popen") as popen,
        ):
            t3_invocation.spawn_t3_detached(["t3", "tool", "validate-mr"])
        assert popen.call_args.kwargs["env"]["FACTORY_INVOCATION_CWD"] == "/mnt/checkout"


class TestVenueFault:
    """Exit 69 is the launcher saying THIS venue cannot run the CLI — nothing was asked or answered."""

    @staticmethod
    def _exited(returncode: int, stderr: str = "") -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=["t3"], returncode=returncode, stdout="", stderr=stderr)

    @pytest.mark.parametrize("returncode", [0, 1, 2, 75, 126, 127])
    def test_any_other_exit_is_not_a_venue_fault(self, returncode: int) -> None:
        assert t3_invocation.venue_fault(returncode, "t3 factory: whatever") is None

    def test_it_names_the_launchers_own_first_line(self) -> None:
        stderr = (
            "t3: WARNING dangling interpreter alias: /tmp/uv -> missing\n"
            "t3 factory: refusing to run — the teatree stack is not available on this host.\n"
            "  more\n"
        )
        with patch.object(t3_invocation, "unreachable_reason", return_value=None):
            fault = t3_invocation.venue_fault(69, stderr)
        assert fault is not None
        assert "t3 factory: refusing to run — the teatree stack is not available on this host." in fault
        assert "not a verdict" in fault
        assert "dangling interpreter alias" not in fault
        assert "more" not in fault

    def test_it_adds_why_the_hook_could_not_declare_its_checkout(self) -> None:
        reason = "compose project 'teatree' runs 2 teatree-worker containers (a, b)"
        with patch.object(t3_invocation, "unreachable_reason", return_value=reason) as why:
            fault = t3_invocation.venue_fault(69, "t3 factory: refusing to run — this checkout is not visible")
        assert fault is not None
        assert reason in fault
        assert why.call_args.args[0] == t3_invocation.hook_checkout_root()

    def test_an_explicit_cwd_is_the_one_explained(self, tmp_path) -> None:
        with patch.object(t3_invocation, "unreachable_reason", return_value=None) as why:
            t3_invocation.venue_fault(69, "", cwd=tmp_path)
        assert why.call_args.args[0] == Path(tmp_path)

    def test_a_silent_launcher_is_still_named(self) -> None:
        with patch.object(t3_invocation, "unreachable_reason", return_value=None):
            fault = t3_invocation.venue_fault(69, "")
        assert fault is not None
        assert "printed no reason" in fault
