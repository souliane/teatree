"""``t3 tool reap-orphan-groups`` — the reclaim the doctor's WARN names.

The controls here are REAL leaderless groups, planted per test: a session leader that
exits while a CPU-burning child survives is exactly the incident's shape (members
reparented to PID 1, group leader gone, still runnable), and this box carries none of its
own — so a command that reaped nothing would pass a "clean box" assertion.

One class below cannot plant its subject. A pid numbered in the HOST's namespace cannot be
created from inside this container at all, which is the very reason the refusal exists, so
that group is constructed directly and the reader is stubbed. Everything else is real.
"""

import asyncio
import contextlib
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import django.test
from typer.testing import CliRunner

from teatree.agents.lane_b.config import LaneBToolConfig
from teatree.agents.lane_b.shell import build_shell_toolset
from teatree.cli import app
from teatree.cli.reap_orphan_groups import refusal_for
from teatree.core.cleanup.orphan_process_groups import GroupMember, OrphanGroup, OrphanSurvey
from tests._process_table_venue import blinded_process_table

runner = CliRunner()

_SURVEY = "teatree.cli.reap_orphan_groups.survey_orphan_groups"
_SETTLE_SECONDS = 0.4
_POLL_SECONDS = 0.05
_WAIT_SECONDS = 30.0
_STATE_FIELD = 0
_PGRP_FIELD = 2

#: The holder stays outside the planted group but in its session. Its direct ``true``
#: child joins that group and remains a real zombie until the holder waits for it.
_GROUP_HOLDER = """
import subprocess, sys
leader = subprocess.Popen(sys.argv[1], shell=True, process_group=0)
zombie = subprocess.Popen(["true"], process_group=leader.pid)
leader.wait()
print(leader.pid, flush=True)
sys.stdin.read()
zombie.wait()
"""


def _member_states(pgid: int) -> list[str]:
    """Every member of *pgid* as the kernel reports it, via procfs.

    Deliberately NOT the production probe: ``os.killpg(pgid, 0)`` succeeds for an all-zombie
    group, so a test sharing that call structurally cannot catch the bug this file pins.
    """
    states = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            raw = (entry / "stat").read_text(encoding="utf-8", errors="replace")
            fields = raw[raw.rindex(")") + 1 :].split()
        except (OSError, ValueError):
            continue
        if len(fields) > _PGRP_FIELD and fields[_PGRP_FIELD] == str(pgid):
            states.append(fields[_STATE_FIELD])
    return states


def _group_is_alive(pgid: int) -> bool:
    return any(state != "Z" for state in _member_states(pgid))


def _wait_for_group_death(pgid: int, timeout: float = _WAIT_SECONDS) -> bool:
    """Whether the group is gone within *timeout*.

    SIGTERM is asynchronous, so a read taken the instant ``--apply`` returns races the exit it
    asked for. The bound is generous because the burners saturate a core each and the runner is
    already oversubscribed under xdist, so a signalled spinner is not rescheduled promptly; the
    poll returns the moment the group is gone, so a healthy box pays none of it and "30s" is
    still decisively different from "never".
    """
    deadline = time.monotonic() + timeout
    while _group_is_alive(pgid):
        if time.monotonic() >= deadline:
            return False
        time.sleep(_POLL_SECONDS)
    return True


#: A bounded CPU burner: runnable (so the group is detected) and self-terminating, so a
#: test that dies before its cleanup cannot leave the box burning a core.
_BURN_PY = "import time; e = time.time() + 60; exec('while time.time() < e: pass')"
#: Iteration-bounded rather than clock-bounded: /bin/sh here is dash, which has no $SECONDS.
_BURN_SH = "i=0; while [ $i -lt 90000000 ]; do i=$((i+1)); done"


@contextmanager
def planted_leaderless_group(*, program: str = "sh", tail: str = "") -> Generator[int]:
    """A real group whose leader has exited and whose child is still burning CPU.

    Its zombie member is a direct child of a holder outside the group, so it remains
    visible after TERM.

    *program* selects the surviving child's PROGRAM WORD, which is what the never-reap
    rules key on — ``sh`` is unprotected, a ``python`` running teatree code is not.
    """
    burner = _BURN_SH if program == "sh" else _BURN_PY
    argv0 = "sh" if program == "sh" else sys.executable
    child = f"{argv0} -c {shlex.quote(burner)}"
    holder = subprocess.Popen(
        [sys.executable, "-c", _GROUP_HOLDER, f"{child} {tail} & exec sleep 1"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert holder.stdin is not None
    assert holder.stdout is not None
    pgid = int(holder.stdout.readline())
    try:
        yield pgid
    finally:
        with contextlib.suppress(OSError):
            os.killpg(pgid, signal.SIGKILL)
        holder.stdin.close()
        holder.wait(timeout=_WAIT_SECONDS)
        holder.stdout.close()


@contextmanager
def left_behind_by_the_bash_tool(directory: Path, *, child: str) -> Generator[int]:
    """The group a finished ``Bash`` call leaves: its background *child*, whose session leader has exited."""
    bash = build_shell_toolset(LaneBToolConfig(fs_root=directory)).tools["Bash"].function
    returned = asyncio.run(bash(f"echo $$ > leader; {child} >/dev/null 2>&1 &"))
    assert returned == "exit=0\n"
    pgid = int((directory / "leader").read_text())
    try:
        yield pgid
    finally:
        with contextlib.suppress(OSError):
            os.killpg(pgid, signal.SIGKILL)


def _reap_now(*args: str):
    return runner.invoke(app, ["tool", "reap-orphan-groups", "--min-age-hours", "0", *args])


def _synthetic(
    *,
    signalable: bool = True,
    argv: tuple[str, ...] = ("/bin/bash", "-c", "while :"),
    pgid: int = 4076652,
) -> OrphanGroup:
    return OrphanGroup(
        pgid=pgid,
        members=(GroupMember(pid=pgid + 1, comm="bash", state="R", argv=argv),),
        age_seconds=9.4 * 24 * 3600,
        cpu_seconds=5.4 * 24 * 3600,
        signalable=signalable,
        source="/proc" if signalable else "/host-proc",
    )


class TestReapsARealLeaderlessGroup(django.test.TestCase):
    def test_dry_run_names_the_group_and_leaves_it_running(self) -> None:
        with planted_leaderless_group() as pgid:
            result = _reap_now("--pgid", str(pgid))

            assert result.exit_code == 0, result.output
            assert str(pgid) in result.output
            assert "--apply" in result.output
            time.sleep(_SETTLE_SECONDS)
            assert _group_is_alive(pgid) is True

    def test_apply_terms_the_group(self) -> None:
        with planted_leaderless_group() as pgid:
            result = _reap_now("--pgid", str(pgid), "--apply")

            assert result.exit_code == 0, result.output
            assert "reclaimed" in result.output
            assert "SURVIVED" not in result.output
            assert _wait_for_group_death(pgid) is True

    def test_a_second_apply_on_a_reaped_group_is_a_no_op(self) -> None:
        with planted_leaderless_group() as pgid:
            assert "SURVIVED" not in _reap_now("--pgid", str(pgid), "--apply").output
            assert _wait_for_group_death(pgid) is True
            again = _reap_now("--pgid", str(pgid), "--apply")

            assert again.exit_code == 0, again.output
            assert f"pgid {pgid}" in again.output
            assert "nothing to reap" in again.output

    def test_an_unrequested_group_is_untouched_when_one_pgid_is_named(self) -> None:
        with planted_leaderless_group() as kept, planted_leaderless_group() as reaped:
            reap = _reap_now("--pgid", str(reaped), "--apply")

            assert "SURVIVED" not in reap.output
            assert _wait_for_group_death(reaped) is True
            time.sleep(_SETTLE_SECONDS)
            assert _group_is_alive(kept) is True

    def test_a_zombie_member_is_not_reported_as_a_survivor(self) -> None:
        with planted_leaderless_group() as pgid:
            result = _reap_now("--pgid", str(pgid), "--apply")

            # The fixture control: without a real zombie the assertion below is vacuous.
            assert "Z" in _member_states(pgid)
            assert "SURVIVED" not in result.output
            assert "reclaimed" in result.output


@unittest.skipUnless(sys.platform == "linux", "reads this venue's own /proc")
class TestAGroupTheBashToolLeavesBehind(django.test.TestCase):
    def setUp(self) -> None:
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_a_burning_child_of_a_finished_call_is_reported_and_reclaimed_like_any_leaderless_group(self) -> None:
        with left_behind_by_the_bash_tool(self.directory, child=f"sh -c {shlex.quote(_BURN_SH)}") as pgid:
            dry_run = _reap_now("--pgid", str(pgid))
            applied = _reap_now("--pgid", str(pgid), "--apply")

            assert f"WOULD REAP  pgid {pgid}" in dry_run.output
            assert "reclaimed" in applied.output
            assert _wait_for_group_death(pgid) is True

    def test_an_idle_child_of_a_finished_call_is_left_alone(self) -> None:
        with left_behind_by_the_bash_tool(self.directory, child="sleep 30") as pgid:
            result = _reap_now("--pgid", str(pgid), "--apply")

            assert f"pgid {pgid}: not reaped" in result.output
            assert _group_is_alive(pgid) is True


class TestRefusesWhatItMustNotSignal(django.test.TestCase):
    def test_a_teatree_path_in_the_arguments_does_not_protect_an_unrelated_program(self) -> None:
        # The defect dogfooding caught: every checkout on this box sits under a path
        # containing "teatree", so matching the whole command line protected every
        # process on the machine and the reaper was a silent no-op.
        under_a_teatree_path = ("/opt/build/teatree/tools/sh", "-c", "while :")

        assert refusal_for(_synthetic(argv=under_a_teatree_path), protected_pgids=set()) == ""

    def test_a_host_namespace_group_is_refused_and_never_signalled(self) -> None:
        # A host pid cannot be created from this container; the refusal is the reason.
        group = _synthetic(signalable=False)
        with (
            patch(_SURVEY, return_value=OrphanSurvey(groups=(group,), gaps=())),
            patch("os.killpg") as killpg,
        ):
            result = _reap_now("--pgid", str(group.pgid), "--apply")

        assert result.exit_code == 1
        assert killpg.call_count == 0
        assert "kill -TERM -4076652" in result.output

    def test_a_refusal_found_by_an_unrequested_sweep_is_reported_without_failing(self) -> None:
        group = _synthetic(signalable=False)
        with (
            patch(_SURVEY, return_value=OrphanSurvey(groups=(group,), gaps=())),
            patch("os.killpg") as killpg,
        ):
            result = _reap_now("--apply")

        assert result.exit_code == 0, result.output
        assert f"REFUSED  pgid {group.pgid}" in result.output
        assert killpg.call_count == 0

    def test_a_protected_member_refuses_a_real_group(self) -> None:
        # A python process running teatree code — the shape the never-reap rule exists for.
        with planted_leaderless_group(program="python", tail="teatree") as pgid, patch("os.killpg") as killpg:
            result = _reap_now("--pgid", str(pgid), "--apply")

        assert result.exit_code == 1
        assert killpg.call_count == 0
        assert "teatree" in result.output

    def test_this_process_group_is_refused(self) -> None:
        own = _synthetic(pgid=os.getpgid(0))

        assert refusal_for(own, protected_pgids={os.getpgid(0)}) != ""

    def test_the_init_group_is_refused(self) -> None:
        assert refusal_for(_synthetic(pgid=1), protected_pgids=set()) != ""

    def test_an_ordinary_group_is_permitted(self) -> None:
        # The control for the four refusals above: without it they could all be
        # satisfied by a predicate that refuses everything.
        assert refusal_for(_synthetic(), protected_pgids=set()) == ""


class TestARequestedReapThatCannotBeProven(django.test.TestCase):
    def test_a_group_that_exited_before_the_signal_is_not_a_failure(self) -> None:
        group = _synthetic()
        with (
            patch(_SURVEY, return_value=OrphanSurvey(groups=(group,), gaps=())),
            patch("os.killpg", side_effect=ProcessLookupError),
        ):
            result = _reap_now("--pgid", str(group.pgid), "--apply")

        assert result.exit_code == 0, result.output
        assert f"pgid {group.pgid}: already gone" in result.output

    def test_one_unproven_group_in_a_batch_fails_the_whole_run(self) -> None:
        refused, reclaimed = _synthetic(pgid=4076652), _synthetic(pgid=4076700)
        with (
            patch(_SURVEY, return_value=OrphanSurvey(groups=(refused, reclaimed), gaps=())),
            patch("os.killpg", side_effect=[PermissionError("not permitted"), None]),
        ):
            result = _reap_now("--apply")

        assert result.exit_code == 1, result.output
        assert f"pgid {refused.pgid}: could not signal" in result.output
        assert f"pgid {reclaimed.pgid}: reclaimed" in result.output

    def test_an_unverifiable_reap_exits_1(self) -> None:
        group = _synthetic()
        with (
            patch(_SURVEY, return_value=OrphanSurvey(groups=(group,), gaps=())),
            blinded_process_table(Path("/nonexistent-proc")),
            patch("os.killpg"),
        ):
            result = _reap_now("--pgid", str(group.pgid), "--apply")

        assert result.exit_code == 1, result.output
        assert f"pgid {group.pgid}: could not verify" in result.output
        assert "reclaimed" not in result.output


class TestABlindSurveyIsNotProofOfAbsence(django.test.TestCase):
    def test_a_gap_never_claims_the_box_is_clear(self) -> None:
        gap = "containerised with no host process table at /host-proc"
        with patch(_SURVEY, return_value=OrphanSurvey(groups=(), gaps=(gap,))):
            result = _reap_now()

        assert result.exit_code == 0, result.output
        assert f"BLIND  {gap}" in result.output
        assert "No leaderless process group found in what this venue could read" in result.output
        assert "holding capacity on this box" not in result.output

    def test_a_clean_survey_still_says_the_box_is_clear(self) -> None:
        with patch(_SURVEY, return_value=OrphanSurvey(groups=(), gaps=())):
            result = _reap_now()

        assert result.exit_code == 0, result.output
        assert "No leaderless process group is holding capacity on this box." in result.output
        assert "BLIND" not in result.output


class TestARequestedGroupOutsideTheSurveyIsNamed(django.test.TestCase):
    def test_an_unreadable_venue_exits_1(self) -> None:
        pgid = 4076652
        survey = OrphanSurvey(groups=(), gaps=("this venue's own /proc is unreadable",))
        with (
            patch(_SURVEY, return_value=survey),
            blinded_process_table(Path("/nonexistent-proc")),
            patch("os.killpg") as killpg,
        ):
            result = _reap_now("--pgid", str(pgid), "--apply")

        assert result.exit_code == 1, result.output
        assert f"pgid {pgid}: could not verify" in result.output
        assert killpg.call_count == 0

    def test_a_live_group_that_is_not_leaderless_is_refused_and_never_signalled(self) -> None:
        listed, own = _synthetic(), os.getpgrp()
        with patch(_SURVEY, return_value=OrphanSurvey(groups=(listed,), gaps=())), patch("os.killpg") as killpg:
            result = _reap_now("--pgid", str(listed.pgid), "--pgid", str(own), "--apply")

        assert result.exit_code == 1, result.output
        assert f"pgid {listed.pgid}: reclaimed" in result.output
        assert f"pgid {own}: not reaped" in result.output
        killpg.assert_called_once_with(listed.pgid, signal.SIGTERM)

    def test_a_request_never_claims_the_box_is_clear_while_the_survey_lists_another_group(self) -> None:
        listed, own = _synthetic(), os.getpgrp()
        with patch(_SURVEY, return_value=OrphanSurvey(groups=(listed,), gaps=())), patch("os.killpg") as killpg:
            result = _reap_now("--pgid", str(own), "--apply")

        assert f"pgid {own}: not reaped" in result.output
        assert "holding capacity on this box" not in result.output
        assert killpg.call_count == 0


class TestRegisteredOnTheToolApp(django.test.TestCase):
    def test_the_command_is_reachable(self) -> None:
        assert runner.invoke(app, ["tool", "reap-orphan-groups", "--help"]).exit_code == 0
