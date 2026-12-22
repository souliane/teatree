"""The host-aware process table the reclaim guards read.

The property under test is the failure DIRECTION. A guard that answers "nobody
is inside this checkout" because it is reading a container's own PID namespace
looks identical to one that has checked and found nothing — that is the
shape to avoid, verified on the host and worthless in the venue it ran in. So
every case here asks whether an unanswerable table is reported as unanswerable,
not merely whether the happy path resolves.
"""

import errno
import os
import runpy
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.exceptions import ImproperlyConfigured

from teatree.core.cleanup import peer_tables, process_table
from teatree.core.cleanup.checkout_registry import one_spelling_each
from teatree.core.cleanup.process_table import ProcessTable, read_process_table
from teatree.paths import UnverifiedCanonicalDbAccessError
from tests._process_table_venue import (
    THIS_PROCESS_PID,
    answering_peer,
    blinded_process_table,
    child_working_in,
    holding,
    nested_venue,
    pinned_process_table,
    pod_venue,
    table_with_unreadable_pid,
    this_process_in,
)


def _proc_with(root: Path, placements: dict[str, Path]) -> Path:
    """A fake process table: ``{pid: cwd}``, plus this process, which never counts."""
    for pid, cwd in placements.items():
        (root / pid).mkdir(parents=True)
        (root / pid / "cwd").symlink_to(cwd)
        (root / pid / "exe").symlink_to(cwd / "bin" / "process")
    this_process_in(root)
    return root


@pytest.fixture(autouse=True)
def _no_real_proc(tmp_path_factory: pytest.TempPathFactory) -> object:
    """Neither real root leaks in: every case names the table it is testing."""
    absent = tmp_path_factory.mktemp("no-proc") / "absent"
    with pinned_process_table(venue=absent, host=absent):
        yield


class TestHolds:
    def test_a_process_working_inside_the_directory_holds_it(self, tmp_path: Path) -> None:
        checkout = tmp_path / "checkout"
        table = ProcessTable(frozenset({checkout / "src"}), "/proc")

        assert table.holds(checkout) is True

    def test_a_process_working_beside_the_directory_does_not(self, tmp_path: Path) -> None:
        table = ProcessTable(frozenset({tmp_path / "elsewhere"}), "/proc")

        assert table.holds(tmp_path / "checkout") is False

    def test_a_symlinked_spelling_of_a_held_directory_still_reads_as_held(self, tmp_path: Path) -> None:
        """The reapers ask under whichever spelling sorts first, and the kernel only ever answers canonically."""
        real = tmp_path / "real"
        (real / "src").mkdir(parents=True)
        link = tmp_path / "link"
        link.symlink_to(real)
        table = ProcessTable(frozenset({(real / "src").resolve()}), "/proc")

        assert table.holds(real.resolve()) is True, "the control: the probe can detect what it looks for"
        assert table.holds(link) is True, "a live agent inside was queued for deletion under this spelling"
        assert one_spelling_each(frozenset({str(real), str(link)})) == [link], (
            "and the failing spelling is the one the reapers are handed"
        )


class TestRefuseReason:
    def test_a_usable_table_refuses_nothing(self) -> None:
        assert ProcessTable(frozenset(), "/proc", ("2 of 9 process(es) are unknowable",)).refuse_reason() == ""

    def test_an_unusable_table_refuses_with_its_gaps(self) -> None:
        assert ProcessTable(frozenset(), "", ("no readable table",)).refuse_reason() == "no readable table"

    def test_an_unusable_table_with_no_gap_still_refuses(self) -> None:
        assert ProcessTable(frozenset(), "").refuse_reason() == "the process table could not be read"


class TestSourceSelection:
    @pytest.mark.parametrize(("nspid", "expected"), [("NSpid:\t41\t7\n", "pid:[42]"), ("NSpid:\t41\n", "")])
    def test_nested_namespace_requires_host_side_depth_two(self, tmp_path: Path, nspid: str, expected: str) -> None:
        with nested_venue(tmp_path, host_nspid=nspid):
            assert process_table.nested_pid_namespace() == expected

    def test_nested_namespace_is_empty_without_a_host_table(self, tmp_path: Path) -> None:
        with blinded_process_table(tmp_path / "absent"):
            assert process_table.nested_pid_namespace() == ""

    def test_own_recorder_excludes_its_checkout_shell_ancestors(self, tmp_path: Path) -> None:
        checkout = tmp_path / "checkout"
        peer = tmp_path / "peer"
        root = _proc_with(tmp_path / "host-proc", {"200": checkout, "300": peer})
        (root / THIS_PROCESS_PID / "stat").write_text(f"{THIS_PROCESS_PID} (recorder) S 200 0 0\n")
        (root / "200" / "stat").write_text("200 (shell) S 1 0 0\n")
        (root / "1").mkdir()
        (root / "1" / "stat").write_text("1 (init) S 0 0 0\n")
        with patch.object(process_table, "_HOST_PROC_ROOT", root):
            assert read_process_table().holds(checkout)
            recorder = read_process_table(exclude_ancestors=True)
        assert recorder.usable
        assert not recorder.holds(checkout)
        assert recorder.holds(peer)

    @pytest.mark.parametrize(
        "unreadable", [UnverifiedCanonicalDbAccessError(Path("/elsewhere")), PermissionError(13, "Permission denied")]
    )
    def test_unread_live_run_records_leave_every_directory_held(self, tmp_path: Path, unreadable: Exception) -> None:
        root = _proc_with(tmp_path / "host-proc", {"200": tmp_path / "elsewhere"})
        with (
            patch.object(process_table, "_HOST_PROC_ROOT", root),
            patch("teatree.core.live_runs.data_dir_root", side_effect=unreadable),
        ):
            table = read_process_table(exclude_ancestors=True)

        assert table.usable, "an unusable table lets a run's exit release its checkout"
        assert table.holds(tmp_path / "any-checkout")
        assert "the live-run records could not be read" in table.eviction_refuse_reason()

    def test_the_host_mount_wins_over_this_namespace(self, tmp_path: Path) -> None:
        host = _proc_with(tmp_path / "host-proc", {"11": tmp_path / "on-the-host"})
        own = _proc_with(tmp_path / "proc", {"22": tmp_path / "in-the-container"})
        with (
            patch.object(process_table, "_HOST_PROC_ROOT", host),
            patch.object(process_table, "_OWN_PROC_ROOT", own),
        ):
            table = read_process_table()

        assert table.usable
        assert table.holds(tmp_path / "on-the-host")
        assert not table.holds(tmp_path / "in-the-container")

    def test_this_namespace_is_the_answer_when_it_is_itself_the_host(self, tmp_path: Path) -> None:
        own = _proc_with(tmp_path / "proc", {"22": tmp_path / "checkout"})
        (own / "1").mkdir()
        (own / "1/cgroup").write_text("0::/\n", encoding="utf-8")
        (own / "self/ns").mkdir()
        (own / "self/ns/pid").symlink_to("pid:[4026531836]")
        with patch.object(process_table, "_OWN_PROC_ROOT", own):
            table = read_process_table()

        assert table.usable
        assert table.holds(tmp_path / "checkout")

    def test_a_readable_local_table_cannot_authorize_cleanup_when_cgroup_is_unreadable(self, tmp_path: Path) -> None:
        checkout = tmp_path / "checkout"
        own = _proc_with(tmp_path / "proc", {"22": checkout})
        (own / "1/cgroup").mkdir(parents=True)
        with patch.object(process_table, "_OWN_PROC_ROOT", own):
            assert read_process_table(venue_only=True).holds(checkout)
            table = read_process_table()

        assert not table.usable
        assert "container identity could not be determined" in table.refuse_reason()

    @pytest.mark.parametrize("cgroup", ["0::/\n", "0::/init.scope\n"])
    def test_markerless_cgroup_needs_independent_host_evidence(self, tmp_path: Path, cgroup: str) -> None:
        local_checkout = tmp_path / "local-checkout"
        host_checkout = tmp_path / "host-checkout"
        own = _proc_with(tmp_path / "proc", {"22": local_checkout})
        (own / "1").mkdir()
        (own / "1/cgroup").write_text(cgroup, encoding="utf-8")
        (own / "self/ns").mkdir()
        (own / "self/ns/pid").symlink_to("pid:[42]")
        host = _proc_with(tmp_path / "host-proc", {"11": host_checkout})
        with patch.object(process_table, "_OWN_PROC_ROOT", own):
            assert read_process_table(venue_only=True).holds(local_checkout)
            table = read_process_table()
            with patch.object(process_table, "_HOST_PROC_ROOT", host):
                recovered = read_process_table()

        assert not table.usable
        assert "container identity could not be determined" in table.refuse_reason()
        assert recovered.usable
        assert recovered.holds(host_checkout)
        assert not recovered.holds(local_checkout)

    def test_containerised_with_no_host_mount_is_unusable(self, tmp_path: Path) -> None:
        """The shape: a readable table that answers about the wrong namespace."""
        own = _proc_with(tmp_path / "proc", {"1": tmp_path / "container-entrypoint"})
        marker = tmp_path / ".dockerenv"
        marker.touch()
        with (
            patch.object(process_table, "_OWN_PROC_ROOT", own),
            patch.object(process_table, "_CONTAINER_MARKERS", (marker,)),
        ):
            table = read_process_table()

        assert not table.usable, "a container's own namespace must never pass as the host's"
        assert any("host process table" in gap for gap in table.gaps)

    def test_a_mounted_host_table_is_read(self, tmp_path: Path) -> None:
        host = _proc_with(tmp_path / "host-proc", {"11": tmp_path / "on-the-host"})
        with patch.object(process_table, "_HOST_PROC_ROOT", host):
            table = read_process_table()

        assert table.holds(tmp_path / "on-the-host")

    def test_no_readable_table_anywhere_is_unusable(self) -> None:
        table = read_process_table()

        assert not table.usable
        assert table.gaps


class TestPartialVisibility:
    def test_unreadable_status_keeps_the_gap_strict(self, tmp_path: Path) -> None:
        hidden_status = tmp_path / "host-proc" / "21" / "status"
        read_text = Path.read_text

        def gated_status(path: Path, *args: object, **kwargs: object) -> str:
            if path == hidden_status:
                raise PermissionError
            return read_text(path, *args, **kwargs)

        with patch.object(Path, "read_text", gated_status):
            table = table_with_unreadable_pid(tmp_path, nspid="NSpid:\t21\n")
        assert table.host_namespace_gaps == ()
        assert table.eviction_refuse_reason(nested_writer=True) == "pid 21 (claude) is unreadable by this uid"

    @pytest.mark.parametrize(
        ("nspid", "expected_gaps"),
        [("NSpid:\t21\n", ("pid 21 (claude) is unreadable by this uid",)), ("NSpid:\t21\t7\n", ()), ("", ())],
    )
    def test_only_root_namespace_gap_may_be_set_aside(
        self, tmp_path: Path, nspid: str, expected_gaps: tuple[str, ...]
    ) -> None:
        table = table_with_unreadable_pid(tmp_path, nspid=nspid)
        gap = "pid 21 (claude) is unreadable by this uid"
        assert table.eviction_refuse_reason() == gap
        assert table.host_namespace_gaps == expected_gaps
        assert table.eviction_refuse_reason(nested_writer=True) == ("" if expected_gaps else gap)

    @pytest.mark.parametrize(
        ("name", "state", "threads", "expected_refusal"),
        [
            ("python", "S", "1", "pid 21 (python) is unreadable by this uid"),
            ("ssh-agent", "S", "1", ""),
            ("python", "Z", "1", ""),
            ("python", "Z", "2", "pid 21 (python) is unreadable by this uid"),
        ],
    )
    def test_eviction_only_tolerates_known_unreadable_processes(
        self, tmp_path: Path, name: str, state: str, threads: str, expected_refusal: str
    ) -> None:
        table = table_with_unreadable_pid(tmp_path, status=f"State:\t{state}\nThreads:\t{threads}\n", name=name)

        assert table.refuse_reason() == ""
        assert table.eviction_refuse_reason() == expected_refusal

    @pytest.mark.parametrize(
        ("gids", "expected_refusal"),
        [
            ("1002\t1002\t1002\t1002", ""),
            ("1001\t1001\t1002\t1001", ""),
            ("1001\t1001\t1001\t1001", "pid 21 (t3) is unreadable by this uid"),
        ],
    )
    def test_a_same_uid_process_under_another_gid_is_unreadable_by_design_not_unknown(
        self, tmp_path: Path, gids: str, expected_refusal: str
    ) -> None:
        """The kernel lets a process read another's links only when uid AND gid match, like another uid's."""
        with patch.object(process_table.os, "getegid", return_value=1001):
            table = table_with_unreadable_pid(tmp_path, name="t3", status=f"State:\tS\nThreads:\t1\nGid:\t{gids}\n")

        assert table.refuse_reason() == ""
        assert table.eviction_refuse_reason() == expected_refusal

    def test_eviction_tolerates_an_unreadable_process_of_another_user(self, tmp_path: Path) -> None:
        table = table_with_unreadable_pid(tmp_path, name="python", uid_offset=1)

        assert table.eviction_refuse_reason() == ""

    def test_a_table_no_process_answers_is_unusable(self, tmp_path: Path) -> None:
        """Listed-but-mute is the blind case, and it must not read as "nobody is inside"."""
        host = tmp_path / "host-proc"
        (host / "42").mkdir(parents=True)  # a pid dir with no cwd/exe link at all
        this_process_in(host)
        with patch.object(process_table, "_HOST_PROC_ROOT", host):
            table = read_process_table()

        assert not table.usable
        assert any("no pid" in gap and "answered" in gap for gap in table.gaps)

    def test_one_unreadable_pid_is_a_gap_not_a_refusal(self, tmp_path: Path) -> None:
        """``fd`` sits behind ``ptrace_may_access``, so a shared box always has mute pids.

        Demanding every answer refuses forever — 35 of 325 pids on the measured host
        are unreadable — and takes the artifact pass, the ``clean-all`` liveness guard
        and the worktree GC down with it. The cost of a mute pid is reclaim, not safety.
        """
        host = _proc_with(tmp_path / "host-proc", {"11": tmp_path / "checkout"})
        hidden = host / "12" / "fd" / "0"
        hidden.parent.mkdir(parents=True)
        hidden.symlink_to(tmp_path / "unknown")
        readlink = Path.readlink
        unreadable = PermissionError()

        def _readlink(path: Path) -> Path:
            if path == hidden:
                raise unreadable
            return readlink(path)

        with patch.object(process_table, "_HOST_PROC_ROOT", host), patch.object(Path, "readlink", _readlink):
            table = read_process_table()

        assert table.usable
        assert table.refuse_reason() == ""
        assert table.holds(tmp_path / "checkout")
        assert any("unknowable" in gap for gap in table.gaps), "what went unread is still reported"

    @pytest.mark.parametrize(
        "unreadable",
        [PermissionError(errno.EACCES, "Permission denied"), OSError(errno.EIO, "Input/output error")],
    )
    def test_an_unreadable_executable_is_a_gap_not_a_refusal(
        self,
        tmp_path: Path,
        unreadable: OSError,
    ) -> None:
        host = _proc_with(tmp_path / "host-proc", {"11": tmp_path / "checkout"})
        hidden = host / "11" / "exe"
        readlink = Path.readlink

        def _readlink(path: Path) -> Path:
            if path == hidden:
                raise unreadable
            return readlink(path)

        with patch.object(process_table, "_HOST_PROC_ROOT", host), patch.object(Path, "readlink", _readlink):
            table = read_process_table()

        assert table.usable
        assert any("executable" in gap and "11" in gap for gap in table.gaps)

    def test_eviction_names_a_same_user_pid_whose_only_unreadable_link_is_its_executable(self, tmp_path: Path) -> None:
        host = _proc_with(tmp_path / "host-proc", {"11": tmp_path / "checkout"})
        hidden = host / "11" / "exe"
        readlink = Path.readlink

        def _readlink(path: Path) -> Path:
            if path == hidden:
                raise PermissionError(errno.EACCES, "Permission denied")
            return readlink(path)

        with patch.object(process_table, "_HOST_PROC_ROOT", host), patch.object(Path, "readlink", _readlink):
            table = read_process_table()

        assert table.refuse_reason() == ""
        assert table.eviction_refuse_reason() == "pid 11 (unknown) is unreadable by this uid"

    def test_an_executable_that_disappears_with_its_pid_is_benign(self, tmp_path: Path) -> None:
        host = _proc_with(tmp_path / "host-proc", {"11": tmp_path / "checkout"})
        (host / "11" / "exe").unlink()

        with patch.object(process_table, "_HOST_PROC_ROOT", host):
            table = read_process_table()

        assert table.usable
        assert table.gaps == ()

    @pytest.mark.parametrize("source", ["fd", "map_files"])
    def test_an_open_path_holds_its_checkout_when_cwd_and_exe_are_elsewhere(
        self,
        tmp_path: Path,
        source: str,
    ) -> None:
        host = _proc_with(tmp_path / "host-proc", {"7": tmp_path / "elsewhere"})
        held = tmp_path / "checkout" / "node_modules" / "library.js"
        held.parent.mkdir(parents=True)
        held.touch()
        links = host / "7" / source
        links.mkdir()
        (links / "0").symlink_to(held)
        with patch.object(process_table, "_HOST_PROC_ROOT", host):
            table = read_process_table()

        assert table.holds(tmp_path / "checkout")

    def test_the_binary_a_process_runs_places_it_too(self, tmp_path: Path) -> None:
        """A daemon started from a venv keeps its cwd elsewhere; its ``exe`` is the tell."""
        host = tmp_path / "host-proc"
        (host / "7").mkdir(parents=True)
        (host / "7" / "cwd").symlink_to(tmp_path / "elsewhere")
        (host / "7" / "exe").symlink_to(tmp_path / "checkout" / ".venv" / "bin" / "python")
        this_process_in(host)
        with patch.object(process_table, "_HOST_PROC_ROOT", host):
            table = read_process_table()

        assert table.holds(tmp_path / "checkout")


class TestThisProcessIsNeverItsOwnWitness:
    """The reaper holds a descriptor on what it is about to delete."""

    def test_this_processs_own_descriptor_does_not_hold_a_directory(self, tmp_path: Path) -> None:
        host = _proc_with(tmp_path / "host-proc", {"11": tmp_path / "elsewhere"})
        holding(host / THIS_PROCESS_PID, tmp_path / "checkout" / ".venv")

        with patch.object(process_table, "_HOST_PROC_ROOT", host):
            table = read_process_table()

        assert table.usable
        assert not table.holds(tmp_path / "checkout")

    def test_the_same_descriptor_under_another_pid_does_hold_it(self, tmp_path: Path) -> None:
        """The control: it is WHOSE descriptor it is that decides, not the descriptor."""
        host = _proc_with(tmp_path / "host-proc", {"11": tmp_path / "elsewhere"})
        holding(host / "12", tmp_path / "checkout" / ".venv")

        with patch.object(process_table, "_HOST_PROC_ROOT", host):
            table = read_process_table()

        assert table.holds(tmp_path / "checkout")

    def test_the_pid_dropped_is_the_one_the_table_calls_self_not_os_getpid(self, tmp_path: Path) -> None:
        """A bind-mounted host table numbers this process by its HOST pid."""
        host = _proc_with(tmp_path / "host-proc", {})
        (host / str(os.getpid())).mkdir()
        holding(host / str(os.getpid()), tmp_path / "checkout" / ".venv")

        with patch.object(process_table, "_HOST_PROC_ROOT", host):
            table = read_process_table()

        assert table.holds(tmp_path / "checkout"), "the container's own pid names another process on the host"

    def test_a_placed_pid_is_never_taken_for_this_process_whatever_pid_the_worker_has(self, tmp_path: Path) -> None:
        with patch.object(os, "getpid", return_value=21):
            venue = runpy.run_path(str(Path(__file__).parents[2] / "_process_table_venue.py"))
        proc = tmp_path / "proc"
        (proc / "22").mkdir(parents=True)
        (proc / "22" / "cwd").symlink_to(tmp_path / "checkout")
        venue["this_process_in"](proc)

        with patch.object(process_table, "_HOST_PROC_ROOT", proc):
            table = read_process_table()

        assert table.usable, table.gaps
        assert table.holds(tmp_path / "checkout")

    def test_this_processs_executable_does_not_place_it_either(self, tmp_path: Path) -> None:
        """``exe`` points into the venv the pass itself runs from, in every checkout it sweeps."""
        host = _proc_with(tmp_path / "host-proc", {"11": tmp_path / "elsewhere"})
        (host / THIS_PROCESS_PID / "exe").symlink_to(tmp_path / "checkout" / ".venv" / "bin" / "python")

        with patch.object(process_table, "_HOST_PROC_ROOT", host):
            table = read_process_table()

        assert not table.holds(tmp_path / "checkout")

    def test_a_table_that_will_not_say_which_process_this_is_is_unusable(self, tmp_path: Path) -> None:
        host = _proc_with(tmp_path / "host-proc", {"11": tmp_path / "checkout"})
        (host / "self").unlink()

        with patch.object(process_table, "_HOST_PROC_ROOT", host):
            table = read_process_table()

        assert not table.usable
        assert any("which process this is" in gap for gap in table.gaps)

    def test_a_table_holding_only_this_process_has_told_us_nothing(self, tmp_path: Path) -> None:
        host = tmp_path / "host-proc"
        host.mkdir()
        this_process_in(host)

        with patch.object(process_table, "_HOST_PROC_ROOT", host):
            table = read_process_table()

        assert not table.usable


class TestPodVenue:
    """A Kubernetes pod has no host table: it counts its own processes, and every peer pod that shares the volume."""

    def test_a_child_of_this_pod_holds_the_directory_it_works_in(self, tmp_path: Path) -> None:
        worked_in, elsewhere = tmp_path / "worked-in", tmp_path / "elsewhere"
        worked_in.mkdir()
        elsewhere.mkdir()

        with pod_venue(venue=Path("/proc"), marker=tmp_path / ".dockerenv"), child_working_in(worked_in):
            table = read_process_table()

        assert table.usable
        assert table.holds(worked_in)
        assert not table.holds(elsewhere)
        assert table.eviction_refuse_reason() == ""

    @pytest.mark.parametrize("kubernetes", [False, True], ids=["marker", "kubernetes"])
    def test_a_path_a_fresh_peer_table_lists_is_held(self, tmp_path: Path, *, kubernetes: bool) -> None:
        peers_directory = tmp_path / "peers-work-here"
        peers_directory.mkdir()
        peer = ProcessTable(frozenset({peers_directory}), "/proc")

        with (
            pod_venue(
                venue=Path("/proc"), marker=tmp_path / ".dockerenv", roster=lambda: ("peer-a",), kubernetes=kubernetes
            ),
            answering_peer("peer-a", peer),
        ):
            table = read_process_table()

        assert table.usable
        assert table.holds(peers_directory)
        assert table.source == "/proc + 1 peer table(s)"

    @pytest.mark.parametrize("kubernetes", [False, True], ids=["marker", "kubernetes"])
    def test_a_peer_that_does_not_answer_refuses_the_whole_table(self, tmp_path: Path, *, kubernetes: bool) -> None:
        with (
            pod_venue(
                venue=Path("/proc"), marker=tmp_path / ".dockerenv", roster=lambda: ("peer-a",), kubernetes=kubernetes
            ),
            patch.object(peer_tables, "ANSWER_SECONDS", 0.05),
        ):
            table = read_process_table()

        assert not table.usable
        assert table.eviction_refuse_reason().startswith("pod peer-a has published no table")

    def test_a_process_a_peer_could_not_read_refuses_eviction_naming_the_pod(self, tmp_path: Path) -> None:
        peer = ProcessTable(frozenset(), "/proc", eviction_gaps=("pid 7 (claude) is unreadable by this uid",))

        with (
            pod_venue(venue=Path("/proc"), marker=tmp_path / ".dockerenv", roster=lambda: ("peer-a",)),
            answering_peer("peer-a", peer),
        ):
            table = read_process_table()

        assert table.usable
        assert table.eviction_refuse_reason() == "pod peer-a: pid 7 (claude) is unreadable by this uid"

    def test_a_venue_no_overlay_calls_a_pod_keeps_the_refusal_it_always_had(self, tmp_path: Path) -> None:
        with pod_venue(venue=Path("/proc"), marker=tmp_path / ".dockerenv", roster=None):
            table = read_process_table()
            host_refusal = process_table.host_proc_root()[1]

        assert not table.usable
        assert host_refusal.startswith("containerised with no host process table")
        assert table.refuse_reason() == host_refusal

    def test_a_reader_that_leaves_its_ancestors_out_gets_no_pod_answer(self, tmp_path: Path) -> None:
        with pod_venue(venue=Path("/proc"), marker=tmp_path / ".dockerenv"):
            table = read_process_table(exclude_ancestors=True)

        assert not table.usable
        assert "containerised with no host process table" in table.refuse_reason()

    @pytest.mark.parametrize(
        ("raised", "cause"),
        [
            (
                RuntimeError("the Kubernetes API answered 403 to GET /pods"),
                "RuntimeError: the Kubernetes API answered 403",
            ),
            (ImproperlyConfigured("no overlays"), "ImproperlyConfigured: no overlays"),
        ],
    )
    def test_a_roster_or_registry_that_raises_refuses_and_says_why(
        self, tmp_path: Path, raised: Exception, cause: str
    ) -> None:
        with (
            pod_venue(venue=Path("/proc"), marker=tmp_path / ".dockerenv"),
            patch("teatree.core.overlay_loader.get_all_overlays", side_effect=raised),
        ):
            table = read_process_table()

        assert not table.usable
        assert f"the pod roster could not be read ({cause}" in table.refuse_reason()
