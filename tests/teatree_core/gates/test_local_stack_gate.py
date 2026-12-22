"""``worktree start`` below the host memory floor refuses with exit 1 and leaves the FSM alone; above it, it starts.

No count caps the stacks and nothing queues a refused start.
"""

import tempfile
from collections.abc import Iterator
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.config import get_effective_settings
from teatree.core.admission_pressure import MachineSignal
from teatree.core.gates import local_stack_gate as gate_mod
from teatree.core.gates.provision_admission_gate import ProvisionAdmissionVerdict
from teatree.core.management.commands import worktree as worktree_cmd
from teatree.core.models import ConfigSetting, Ticket, Worktree


@pytest.fixture(autouse=True)
def _healthy_host_resources() -> Iterator[None]:
    with (
        patch("teatree.core.gates.provision_admission_gate.read_disk_used_percent", return_value=0.0),
        patch(
            "teatree.core.gates.provision_admission_gate.read_machine_signal",
            return_value=MachineSignal(cores=8, load1=1.0, ram_available_gb=8.0),
        ),
    ):
        yield


def _worktree(*, overlay: str = "t3-heavy", ticket_number: str, state: Worktree.State) -> Worktree:
    ticket = Ticket.objects.create(
        overlay=overlay,
        issue_url=f"https://example.com/{overlay}/issues/{ticket_number}",
    )
    return Worktree.objects.create(
        overlay=overlay,
        ticket=ticket,
        repo_path="backend",
        branch=f"{ticket_number}-feat",
        state=state,
    )


class TestWorktreeStartBelowTheMemoryFloor(TestCase):
    def test_the_start_is_refused_with_exit_1_and_the_reason_and_the_fsm_stays_put(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt_dir = Path(tmp) / "backend"
            wt_dir.mkdir()
            candidate = _worktree(ticket_number="6002", state=Worktree.State.PROVISIONED)
            candidate.extra = {"worktree_path": str(wt_dir)}
            candidate.save()
            err = StringIO()
            with (
                patch.object(worktree_cmd, "resolve_worktree", return_value=candidate),
                patch.object(
                    gate_mod,
                    "check_provision_admission",
                    return_value=ProvisionAdmissionVerdict.hold("memory_pressure"),
                ),
                patch.object(worktree_cmd, "WorktreeStartRunner") as runner,
                pytest.raises(SystemExit) as exc_info,
            ):
                call_command("worktree", "start", path=str(wt_dir), stderr=err)

        assert exc_info.value.code == 1
        assert "Resource admission refused" in err.getvalue()
        assert str(wt_dir) in err.getvalue()
        assert "memory_pressure" in err.getvalue()
        runner.assert_not_called()
        candidate.refresh_from_db()
        assert candidate.state == Worktree.State.PROVISIONED


class TestTheGateAboveTheFloor(TestCase):
    def test_a_second_ticket_starts_while_another_stack_runs(self) -> None:
        _worktree(ticket_number="700", state=Worktree.State.SERVICES_UP)
        candidate = _worktree(ticket_number="701", state=Worktree.State.PROVISIONED)
        gate_mod.refuse_start_below_memory_floor(candidate, write_err=pytest.fail)

    def test_an_empty_workspace_is_never_refused(self) -> None:
        with patch.object(gate_mod, "check_provision_admission", return_value=ProvisionAdmissionVerdict.hold("ram")):
            gate_mod.refuse_start_below_memory_floor(None, write_err=pytest.fail)


class TestRetiredCountSetting(TestCase):
    def test_a_stored_row_for_the_retired_key_is_ignored_not_fatal(self) -> None:
        ConfigSetting.objects.set_value("max_concurrent_local_stacks", 1)
        ConfigSetting.objects.set_value("max_concurrent_local_stacks", 2, scope="t3-heavy")
        assert not hasattr(get_effective_settings(), "max_concurrent_local_stacks")
