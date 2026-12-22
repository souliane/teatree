"""The hook tier's reading of the loop registry — liveness, pruning and who drives the loop-driven Stop gates."""

import contextlib
import os
import sys
import time
from collections.abc import Generator
from pathlib import Path

import pytest

from hooks.scripts import loop_registry_liveness
from hooks.scripts.loop_registry_liveness import prune_dead_owner
from hooks.scripts.loop_registry_path import OWNER_LOOP, loop_registry_path, read_loop_registry
from tests._loop_registry import write_loop_registry


@pytest.fixture(autouse=True)
def _isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reg_dir = tmp_path / "data"
    reg_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("T3_LOOP_REGISTRY_DIR", str(reg_dir))


def _live_pid() -> int:
    return os.getpid()


def _owner_entry(session_id: str, agent_id: str, pid: int) -> dict:
    return {OWNER_LOOP: {"session_id": session_id, "agent_id": agent_id, "pid": pid}}


@contextlib.contextmanager
def _teatree_unimportable() -> Generator[None]:
    """Make ``import teatree*`` raise, as in a hook interpreter with no teatree on ``sys.path``."""

    class _BlockTeatree:
        def find_spec(self, name: str, path: object = None, target: object = None) -> None:
            if name == "teatree" or name.startswith("teatree."):
                msg = f"No module named {name!r}"
                raise ModuleNotFoundError(msg)

    saved = {k: v for k, v in sys.modules.items() if k == "teatree" or k.startswith("teatree.")}
    for k in saved:
        del sys.modules[k]
    finder = _BlockTeatree()
    sys.meta_path.insert(0, finder)
    try:
        yield
    finally:
        with contextlib.suppress(ValueError):
            sys.meta_path.remove(finder)
        sys.modules.update(saved)


class TestOwnershipDegradesWithoutTeatree:
    """A hook must never raise to the session when ``teatree`` is unimportable."""

    def test_session_owns_loop_false_when_teatree_unimportable(self) -> None:
        write_loop_registry(_owner_entry("owner-y", "a", _live_pid()))
        with _teatree_unimportable():
            assert loop_registry_liveness.session_owns_loop("owner-y") is False

    def test_prune_dead_owner_degrades_when_teatree_unimportable(self) -> None:
        registry = _owner_entry("s", "a", _live_pid())
        with _teatree_unimportable():
            assert loop_registry_liveness.prune_dead_owner(registry) == {}


#: Above the kernel's maximum pid, so no process can ever hold it here.
_DEAD_PID = 2**22 + 7


class TestDeadEntriesArePrunedWhateverNamespaceTheyName:
    def test_a_dead_entry_is_pruned_whatever_namespace_it_names(self) -> None:
        entry = {"session_id": "s", "pid": _DEAD_PID, "pid_namespace": "pid:[4026532000]"}

        assert loop_registry_liveness.prune_dead_owner({OWNER_LOOP: entry}) == {}

    def test_a_legacy_entry_without_a_namespace_is_still_pruned_when_dead(self) -> None:
        assert loop_registry_liveness.prune_dead_owner({OWNER_LOOP: {"session_id": "s", "pid": _DEAD_PID}}) == {}


class TestForeignNamespaceOwnerIsStillReclaimable:
    """A record this reader cannot attribute must not wedge the registry.

    Nothing behind this file expires a record, and a restarted container never returns to
    its old pid namespace — so a keep an owner can never contradict would be permanent and
    every session on the box would stop driving the loop-driven Stop gates.
    """

    SIBLING_CONTAINER = "pid:[4026532000]"

    @pytest.fixture(autouse=True)
    def _foreign_reader(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("teatree.core.loop_lease_liveness.reader_pid_namespace", lambda: "pid:[4026531000]")

    def _own_from_sibling_container(self, pid: int) -> None:
        write_loop_registry(
            {
                OWNER_LOOP: {
                    "session_id": "gone-with-its-container",
                    "agent_id": "a",
                    "pid": pid,
                    "pid_namespace": self.SIBLING_CONTAINER,
                    "heartbeat_ts": int(time.time()),
                }
            }
        )

    def test_a_dead_foreign_owner_stops_owning_the_loop(self) -> None:
        self._own_from_sibling_container(_DEAD_PID)

        assert loop_registry_liveness.session_owns_loop("gone-with-its-container") is False

    def test_a_dead_foreign_owner_does_not_stop_a_fresh_session_driving(self) -> None:
        self._own_from_sibling_container(_DEAD_PID)

        assert loop_registry_liveness.session_drives_loop("fresh-session") is True

    def test_a_live_foreign_owner_still_owns_and_drives(self) -> None:
        # The control: both readers DO read this fixture's record.
        self._own_from_sibling_container(os.getpid())

        assert loop_registry_liveness.session_owns_loop("gone-with-its-container") is True
        assert loop_registry_liveness.session_drives_loop("fresh-session") is False


class TestLoopRegistryRead:
    def test_registry_path_under_configured_dir(self, tmp_path: Path) -> None:
        assert loop_registry_path() == tmp_path / "data" / "loop-registry.json"

    def test_read_missing_registry_returns_empty(self) -> None:
        assert read_loop_registry() == {}

    def test_read_corrupt_registry_returns_empty(self) -> None:
        loop_registry_path().write_text("{ not json", encoding="utf-8")
        assert read_loop_registry() == {}

    def test_write_then_read_roundtrip(self) -> None:
        write_loop_registry(_owner_entry("s1", "a1", _live_pid()))
        assert read_loop_registry() == _owner_entry("s1", "a1", _live_pid())

    def test_prune_removes_dead_owner(self) -> None:
        write_loop_registry(_owner_entry("s1", "a1", 999999))
        assert prune_dead_owner(read_loop_registry()) == {}

    def test_prune_keeps_live_owner(self) -> None:
        write_loop_registry(_owner_entry("s1", "a1", _live_pid()))
        assert prune_dead_owner(read_loop_registry()) == _owner_entry("s1", "a1", _live_pid())
