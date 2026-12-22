"""A run goes through a real client and a real runner over a unix socket, and the runner serves exactly one."""

import errno
import json
import os
import pwd
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import NoReturn
from unittest.mock import patch

import pytest

from teatree.agent_sandbox import client, protocol, runner, trust
from teatree.agent_sandbox.child import ChildSpec, ignore_frame
from teatree.agent_sandbox.env_scope import RUN_CONTEXT_SETTING, TASK_ENV_SETTING
from teatree.agent_sandbox.identity import ChildIdentity, SeparationError
from teatree.agent_sandbox.placement import RunRequest, Seat
from teatree.deploy_layout import BASE_DOCKERFILE
from teatree.ticket_database.suite_server import TEST_DATABASE_ENV_KEY
from teatree.utils import run_database
from tests._agent_sandbox_direct_client import SOCKET_SETTING
from tests._agent_sandbox_job_kit import FakeCluster, running_pods
from tests._agent_sandbox_kit import DIRECT_CLIENT, PROBE_ENV, SRC, child_environment, running_slot

ME = ChildIdentity(uid=os.getuid(), gid=os.getgid())
MY_ACCOUNT = pwd.getpwuid(os.getuid()).pw_name
STRANGER = ChildIdentity(uid=64321, gid=64322)
UNSEPARATED_ENTRYPOINT = (
    "import dataclasses, os, sys; from teatree.agent_sandbox import runner; "
    "sys.exit(runner.run(dataclasses.replace(runner.config_from_env(os.environ), child_identity=None)))"
)
FACTORY_SECRETS = {
    "GITLAB_TOKEN": "glpat-factory",
    "NOTION_TOKEN": "secret-notion",
    "FACTORY_SECRET_KEY": "master-key",
    "FACTORY_SECRET_STORE": "file",
    "STAGE_X": "stage-x-value",
}
LEFTOVER_CHECKOUT = {"project": "group/product", "branch": "main", "ref": "refs/heads/main", "key": "0" * 12}
FORGE_IDENTITY = ("-c", "user.name=Forge", "-c", "user.email=forge@example.test")


def git(directory: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(directory), *args], check=True, capture_output=True, text=True)
    return done.stdout.strip()


def _alive(pid: int) -> bool:
    try:
        state = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").rpartition(")")[2].split()[0]
    except (FileNotFoundError, ProcessLookupError):
        return False
    return state != "Z"


@pytest.fixture
def pods(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[FakeCluster]:
    with running_pods(tmp_path, monkeypatch) as fake:
        monkeypatch.setenv(client.WAIT_SETTING, "5")
        monkeypatch.setenv(runner.CWD_ROOT_SETTING, str(fake.slot.config.cwd_root))
        for name, value in Seat("run-lease:1", "task:1", 60).as_env().items():
            monkeypatch.setenv(name, value)
        monkeypatch.chdir(fake.slot.cwd)
        yield fake


class TestTheChildsEnvironment:
    def test_a_child_started_through_the_slot_sees_none_of_the_workers_secrets(self) -> None:
        with running_slot() as slot:
            result = slot.client("probe", env={**FACTORY_SECRETS, "LANG": "C.UTF-8"})

        seen = child_environment(result)
        assert result.returncode == 0, result.stderr
        assert not set(FACTORY_SECRETS) & set(seen)
        assert not any(value in result.stdout for value in FACTORY_SECRETS.values())
        assert seen["LANG"] == "C.UTF-8"
        assert seen["SLOT_MARK"] == "slot-1"

    def test_a_child_never_sees_a_cdpath_its_slot_was_started_with(self) -> None:
        with running_slot(base_env={"CDPATH": "/srv"}) as slot:
            result = slot.client("probe", env={"LANG": "C.UTF-8"})

        assert result.returncode == 0, result.stderr
        assert "CDPATH" not in child_environment(result)

    def test_a_run_declaring_a_task_name_sees_that_name_and_no_other_secret(self) -> None:
        with running_slot() as slot:
            result = slot.client("probe", env={**FACTORY_SECRETS, TASK_ENV_SETTING: "STAGE_X"})

        seen = child_environment(result)
        assert seen["STAGE_X"] == "stage-x-value"
        assert not {"GITLAB_TOKEN", "NOTION_TOKEN", "FACTORY_SECRET_KEY", "FACTORY_SECRET_STORE"} & set(seen)


class TestTheSuiteThatMakesItsOwnDatabases:
    @pytest.fixture
    def context(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        password = tmp_path / "password"
        password.write_text("drawn\n", encoding="utf-8")
        monkeypatch.setattr(run_database, "PASSWORD_FILE", password)
        snapshot = tmp_path / "run_context.json"
        worktree = {"model": "core.worktree", "fields": {"extra": {TEST_DATABASE_ENV_KEY: "SUITE_DB_URL"}}}
        snapshot.write_text(json.dumps([{"model": "core.ticket", "fields": {"extra": {}}}, worktree]), encoding="utf-8")
        return snapshot

    def test_everything_the_run_starts_reads_the_pods_own_server_from_the_declared_variable(
        self, context: Path
    ) -> None:
        with running_slot(base_env={run_database.SETTING: "17"}) as slot:
            result = slot.client("probe", env={RUN_CONTEXT_SETTING: str(context)})

        assert child_environment(result)["SUITE_DB_URL"] == "postgresql://run:drawn@127.0.0.1:5432/run"

    def test_a_shared_server_is_never_handed_to_such_a_suite(self, context: Path) -> None:
        shared = {"POSTGRES_HOST": "db", "POSTGRES_USER": "someone", "POSTGRES_PASSWORD": "theirs"}
        with running_slot(base_env=shared) as slot:
            result = slot.client("probe", env={RUN_CONTEXT_SETTING: str(context)})

        assert "SUITE_DB_URL" not in child_environment(result)

    def test_a_snapshot_that_cannot_be_read_still_starts_the_run(self, tmp_path: Path) -> None:
        with running_slot(base_env={run_database.SETTING: "17"}) as slot:
            result = slot.client("probe", env={RUN_CONTEXT_SETTING: str(tmp_path / "absent.json")})

        assert result.returncode == 0, result.stderr
        assert "SUITE_DB_URL" not in child_environment(result)


class TestARunLeavesNoTempFilesBehind:
    def _left_by_a_run(self, temp_root: Path) -> str:
        return (
            f"from pathlib import Path; base = Path({str(temp_root)!r}) / 'pytest-of-factory' / 'pytest-0' / 'test_x0';"
            f"base.mkdir(parents=True); (base / 'db.sqlite3').write_text('x');"
            f"(Path({str(temp_root)!r}) / 'probe.log').write_text('x')"
        )

    def test_what_the_runs_user_left_in_its_temp_roots_is_removed_as_that_user(self, tmp_path: Path) -> None:
        temp_root, elsewhere = tmp_path / "var-tmp", tmp_path / "elsewhere"
        temp_root.mkdir()
        elsewhere.mkdir()
        subprocess.run([sys.executable, "-c", self._left_by_a_run(temp_root)], check=True)
        (elsewhere / "kept").write_text("x")

        runner.remove_run_temp((temp_root,), ChildIdentity(os.getuid(), os.getgid()))

        assert list(temp_root.iterdir()) == []
        assert (elsewhere / "kept").exists()

    def test_a_runner_without_a_separate_run_user_never_empties_its_temp_roots(self, tmp_path: Path) -> None:
        temp_root = tmp_path / "var-tmp"
        temp_root.mkdir()
        with running_slot(run_temp_roots=(temp_root,)) as slot:
            result = slot.client("python", self._left_by_a_run(temp_root))
            assert slot.wait_until_gone()

        assert result.returncode == 0, result.stderr
        assert (temp_root / "probe.log").exists(), "the runner's own user also owns files no run wrote"

    def _run_as_the_runners_own_user(self, temp_root: Path, code: str = "") -> None:
        with (
            patch.object(ChildIdentity, "require_cannot_write", lambda _self, _directory: None),
            running_slot(child_identity=ChildIdentity(os.getuid(), os.getgid()), run_temp_roots=(temp_root,)) as slot,
        ):
            result = slot.client("python", code or self._left_by_a_run(temp_root))
            assert slot.wait_until_gone()
        assert result.returncode == 0, result.stderr

    def test_a_run_as_the_runners_own_user_keeps_that_users_temp_files(self, tmp_path: Path) -> None:
        temp_root = tmp_path / "var-tmp"
        temp_root.mkdir()
        (temp_root / "a-persons-own-file").write_text("x")

        self._run_as_the_runners_own_user(temp_root)

        assert (temp_root / "a-persons-own-file").exists()
        assert (temp_root / "probe.log").exists()

    def test_a_run_as_another_user_has_its_temp_files_removed(self, tmp_path: Path) -> None:
        temp_root = tmp_path / "var-tmp"
        temp_root.mkdir()
        (temp_root / "left-by-the-run-user").write_text("x")
        runners_uid = os.geteuid()

        with patch.object(runner.os, "geteuid", lambda: runners_uid + 1):
            self._run_as_the_runners_own_user(temp_root)

        assert list(temp_root.iterdir()) == []

    def test_a_review_checkout_the_run_made_is_released_when_the_run_ends(self, tmp_path: Path) -> None:
        temp_root = tmp_path / "var-tmp"
        temp_root.mkdir()
        checkout = temp_root / "review-checkout"
        git = [shutil.which("git"), "-c", "user.name=run", "-c", "user.email=run@example.invalid"]
        made = (
            f"import subprocess; git = {git!r};"
            f"subprocess.run([*git, 'init', '-q', {str(checkout)!r}], check=True);"
            f"subprocess.run([*git, '-C', {str(checkout)!r}, 'commit', '-q', '--allow-empty', '-m', 'r'], check=True)"
        )
        runners_uid = os.geteuid()

        with patch.object(runner.os, "geteuid", lambda: runners_uid + 1):
            self._run_as_the_runners_own_user(temp_root, made)

        assert not checkout.exists()

    def test_a_cleanup_that_fails_is_logged_and_the_run_keeps_its_status(
        self, tmp_path: Path, capfd: pytest.CaptureFixture[str]
    ) -> None:
        temp_root = tmp_path / "var-tmp"
        temp_root.mkdir()
        runners_uid = os.geteuid()

        with (
            patch.object(runner.os, "geteuid", lambda: runners_uid + 1),
            patch.object(runner, "remove_run_temp", side_effect=subprocess.TimeoutExpired("rm", 120)),
            patch.object(ChildIdentity, "require_cannot_write", lambda _self, _directory: None),
            running_slot(child_identity=ChildIdentity(os.getuid(), os.getgid()), run_temp_roots=(temp_root,)) as slot,
        ):
            result = slot.client("exit-seven")
            assert slot.wait_until_gone()

        assert result.returncode == 7
        assert slot.exit_codes == [7]
        assert "could not remove the run's temp files" in capfd.readouterr().err


class TestTheRunnerHandsItsFolderBackWhenTheRunEnds:
    def _handed_back(self, *, runners_uid: int) -> tuple[list[tuple[Path, int, int]], Path]:
        handed: list[tuple[Path, int, int]] = []

        def hand_back(directory: Path, uid: int, gid: int) -> str:
            handed.append((directory, uid, gid))
            return ""

        with (
            patch.object(runner.os, "geteuid", lambda: runners_uid),
            patch.object(runner.run_directories, "hand_back", hand_back),
            patch.object(ChildIdentity, "require_cannot_write", lambda _self, _directory: None),
            running_slot(child_identity=ChildIdentity(os.getuid(), os.getgid())) as slot,
        ):
            result = slot.client("exit-seven")
            assert slot.wait_until_gone()
        assert result.returncode == 7
        return handed, slot.slot_dir

    def test_a_run_as_another_user_leaves_its_folder_to_that_user_for_the_worker_to_remove(self) -> None:
        handed, slot_dir = self._handed_back(runners_uid=os.geteuid() + 1)

        assert handed == [(slot_dir, os.getuid(), os.getgid())]

    def test_a_finished_child_cannot_report_success_when_the_folder_fails_to_change_owner(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        actual_chown = os.chown
        runners_uid = os.geteuid()
        with (
            patch.object(ChildIdentity, "require_cannot_write", lambda _self, _directory: None),
            running_slot(child_identity=ME) as slot,
        ):

            def failed_chown(path: Path, uid: int, gid: int, *, follow_symlinks: bool = True) -> None:
                if path == slot.slot_dir:
                    raise PermissionError(errno.EACCES, "hand-back denied")
                actual_chown(path, uid, gid, follow_symlinks=follow_symlinks)

            monkeypatch.setattr(os, "geteuid", lambda: runners_uid + 1)
            monkeypatch.setattr(os, "chown", failed_chown)
            result = slot.client("python", "print('child ran')")
            assert slot.wait_until_gone()

        assert result.stdout.strip() == "child ran"
        assert result.returncode == client.EX_TEMPFAIL
        assert "could not be handed back" in result.stderr

    def test_a_run_as_the_runners_own_user_hands_nothing_back(self) -> None:
        handed, _slot_dir = self._handed_back(runners_uid=os.geteuid())

        assert handed == []


class TestTheChildsStreamsAndStatus:
    def test_the_child_reads_and_writes_the_clients_own_streams(self) -> None:
        with running_slot() as slot:
            result = slot.client("upper", stdin="hello slot")

        assert result.stdout == "HELLO SLOT"

    def test_the_childs_exit_status_is_the_clients(self) -> None:
        with running_slot() as slot:
            result = slot.client("exit-seven")

        assert result.returncode == 7

    def test_the_child_starts_in_the_clients_directory(self) -> None:
        with running_slot() as slot:
            result = slot.client("python", "import os; print(os.getcwd())")

        assert Path(result.stdout.strip()).resolve() == slot.cwd.resolve()


class TestOnlyASignedRequestSpawnsAnything:
    def test_an_unsigned_connection_spawns_nothing_and_the_runner_still_serves_the_real_one(
        self, tmp_path: Path
    ) -> None:
        canary = tmp_path / "canary"
        write_canary = f"open({str(canary)!r}, 'w').close()"
        with running_slot() as slot:
            request = {"target": "python", "argv": [write_canary], "env": {}, "cwd": str(slot.cwd)}
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as forger:
                forger.connect(str(slot.socket))
                protocol.recv_frame(forger)
                protocol.send_frame(forger, {"signature": "00" * 64, "request": request}, fds=[0, 1, 2])
                assert protocol.recv_frame(forger)[0].get("refused")
            assert not canary.exists()

            result = slot.client("python", "print('real')")

        assert result.stdout.strip() == "real"

    def test_a_connection_that_sends_no_signature_spawns_nothing(self) -> None:
        with running_slot() as slot, socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as anonymous:
            anonymous.connect(str(slot.socket))
            protocol.recv_frame(anonymous)
            protocol.send_frame(anonymous, {"request": {"target": "probe"}}, fds=[0, 1, 2])

            assert "unsigned" in str(protocol.recv_frame(anonymous)[0]["refused"])

    def test_a_request_the_signature_does_not_cover_spawns_nothing(self, tmp_path: Path) -> None:
        canary = tmp_path / "canary"
        with running_slot() as slot, socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as tamperer:
            tamperer.connect(str(slot.socket))
            nonce = bytes.fromhex(str(protocol.recv_frame(tamperer)[0]["nonce"]))
            signature = trust.sign(slot.keys.private, nonce + protocol.canonical({"target": "probe"}))
            request = {
                "target": "python",
                "argv": [f"open({str(canary)!r}, 'w').close()"],
                "env": {},
                "cwd": str(slot.cwd),
            }
            protocol.send_frame(tamperer, {"signature": signature.hex(), "request": request}, fds=[0, 1, 2])
            assert protocol.recv_frame(tamperer)[0].get("refused")

        assert not canary.exists()

    def test_a_request_for_an_unlisted_target_is_refused_and_the_slot_stays_unspent(self) -> None:
        with running_slot() as slot:
            refused = slot.client("rm")
            served = slot.client("python", "print('still here')")

        assert refused.returncode == client.EX_USAGE
        assert "rm" in refused.stderr
        assert served.stdout.strip() == "still here"

    def test_a_malformed_request_is_refused_and_the_slot_stays_unspent(self) -> None:
        with running_slot() as slot, socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sender:
            sender.connect(str(slot.socket))
            nonce = bytes.fromhex(str(protocol.recv_frame(sender)[0]["nonce"]))
            request = {"target": "python", "argv": "not a list", "env": {}, "cwd": str(slot.cwd)}
            signature = trust.sign(slot.keys.private, nonce + protocol.canonical(request))
            protocol.send_frame(sender, {"signature": signature.hex(), "request": request}, fds=[0, 1, 2])

            assert "malformed" in str(protocol.recv_frame(sender)[0]["refused"])

    @pytest.mark.parametrize("extra", [{}, {"checkout": LEFTOVER_CHECKOUT}], ids=["plain", "leftover-checkout-field"])
    def test_a_request_with_a_working_directory_outside_the_root_is_refused_and_starts_nothing(
        self, tmp_path: Path, extra: dict[str, dict[str, str]]
    ) -> None:
        canary = tmp_path / "canary"
        with running_slot() as slot, socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sender:
            sender.connect(str(slot.socket))
            nonce = bytes.fromhex(str(protocol.recv_frame(sender)[0]["nonce"]))
            request = {
                "target": "python",
                "argv": [f"open({str(canary)!r}, 'w').close()"],
                "env": {},
                "cwd": str(tmp_path),
                **extra,
            }
            signature = trust.sign(slot.keys.private, nonce + protocol.canonical(request))
            protocol.send_frame(sender, {"signature": signature.hex(), "request": request}, fds=[0, 1, 2])

            assert "is not under" in str(protocol.recv_frame(sender)[0]["refused"])

        assert not canary.exists()

    def test_a_run_without_the_three_standard_streams_is_refused(self) -> None:
        with running_slot() as slot, socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sender:
            sender.connect(str(slot.socket))
            nonce = bytes.fromhex(str(protocol.recv_frame(sender)[0]["nonce"]))
            request = {"target": "probe", "argv": [], "env": {}, "cwd": str(slot.cwd)}
            signature = trust.sign(slot.keys.private, nonce + protocol.canonical(request))
            protocol.send_frame(sender, {"signature": signature.hex(), "request": request}, fds=[0])

            assert "stdin, stdout and stderr" in str(protocol.recv_frame(sender)[0]["refused"])


@pytest.mark.usefixtures("pods")
class TestTheClientAsACommand:
    def test_run_as_a_command_it_returns_the_childs_status_and_leaves_its_output_on_the_streams(
        self, capfd: pytest.CaptureFixture[str]
    ) -> None:
        status = client.main(["python", "import sys; print('in process'); sys.exit(3)"])

        assert (status, capfd.readouterr().out.strip()) == (3, "in process")

    def test_a_target_whose_binary_is_missing_is_refused_with_the_reason(
        self, capfd: pytest.CaptureFixture[str]
    ) -> None:
        status = client.main(["missing"])

        assert status == client.EX_USAGE
        assert "could not start" in capfd.readouterr().err

    def test_with_no_target_it_says_how_it_is_used(self, capfd: pytest.CaptureFixture[str]) -> None:
        status = client.main([])

        assert status == client.EX_USAGE
        assert "usage" in capfd.readouterr().err


class TestTheChildCannotTakeTheRunnersSocket:
    """A run that binds its own `runner.sock` would be handed the next dispatch's scoped environment and streams."""

    @staticmethod
    def _config(slot_dir: Path, identity: ChildIdentity | None) -> runner.RunnerConfig:
        return runner.RunnerConfig(
            slot_dir=slot_dir,
            public_key=slot_dir / "pub",
            targets={},
            cwd_root=slot_dir,
            child_identity=identity,
        )

    @pytest.fixture
    def stopping_runner(self, monkeypatch: pytest.MonkeyPatch) -> None:
        stopping = threading.Event()
        stopping.set()
        monkeypatch.setattr(runner, "stop_requested", stopping)

    @pytest.fixture
    def slot_dir(self, tmp_path: Path) -> Path:
        slot_dir = tmp_path / "slot"
        slot_dir.mkdir()
        return slot_dir

    @pytest.mark.usefixtures("stopping_runner")
    def test_a_runner_whose_child_could_write_its_socket_directory_binds_nothing_and_says_why(
        self, slot_dir: Path
    ) -> None:
        with pytest.raises(SeparationError, match=f"uid {ME.uid} could write {slot_dir}"):
            runner.serve_one_run(self._config(slot_dir, ME), {})

        assert list(slot_dir.iterdir()) == []

    @pytest.mark.usefixtures("stopping_runner")
    def test_the_deployed_entrypoint_exits_with_a_configuration_error_instead_of_serving(
        self, slot_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setenv(runner.RUNNER_DIR_SETTING, str(slot_dir))
        monkeypatch.setenv(runner.CHILD_USER_SETTING, MY_ACCOUNT)

        status = runner.main()

        assert status == runner.EX_CONFIG
        assert f"uid {ME.uid} could write {slot_dir}" in capsys.readouterr().err
        assert list(slot_dir.iterdir()) == []

    def test_the_deployed_entrypoint_runs_its_child_as_the_account_the_deployment_names(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(runner.CHILD_USER_SETTING, MY_ACCOUNT)

        assert runner.config_from_env(os.environ).child_identity == ME

    def test_with_no_account_named_it_is_the_images_own_user(self) -> None:
        dockerfile = (Path(__file__).resolve().parents[2] / BASE_DOCKERFILE).read_text(encoding="utf-8")

        assert re.findall(r"useradd (?:--\S+ \S+ )*-m -d /home/factory -s /bin/bash (\S+)", dockerfile) == [
            runner.DEFAULT_CHILD_USER
        ]

    def test_a_run_for_a_user_the_kernel_will_not_switch_to_is_refused_and_its_child_never_starts(self) -> None:
        asked_for: list[ChildIdentity | None] = []

        def kernel_refuses(spec: ChildSpec, _fds: list[int]) -> NoReturn:
            asked_for.append(spec.identity)
            raise PermissionError(errno.EPERM, os.strerror(errno.EPERM))

        # Root may switch to any account, so the kernel's answer is given at the spawn the same way on every runner.
        with (
            patch("teatree.agent_sandbox.child.spawn", kernel_refuses),
            running_slot(child_identity=STRANGER) as slot,
        ):
            result = slot.client("python", "print('ran as the runner')")

        assert asked_for == [STRANGER]
        assert result.returncode == client.EX_USAGE
        assert "could not start" in result.stderr
        assert result.stdout == ""


class TestASlotServesOneRun:
    def test_after_its_run_the_runner_exits_and_removes_its_socket(self) -> None:
        with running_slot() as slot:
            first = slot.client("python", "print('one')")
            exited = slot.wait_until_gone()

        assert first.stdout.strip() == "one"
        assert exited
        assert slot.exit_codes == [0]
        assert not slot.socket.exists()

    def test_a_runner_that_cannot_bind_its_socket_fails_loudly_rather_than_serving_nothing(
        self, tmp_path: Path
    ) -> None:
        config = runner.RunnerConfig(
            slot_dir=tmp_path / ("x" * 120),
            public_key=tmp_path / "pub",
            targets={},
            cwd_root=tmp_path,
            child_identity=None,
        )

        with pytest.raises(OSError, match="path"):
            runner.serve_one_run(config, {})


@pytest.fixture
def ticket_checkout(pods: FakeCluster, monkeypatch: pytest.MonkeyPatch) -> Path:
    forge = pods.slot.root / "forge" / "product"
    forge.mkdir(parents=True)
    git(forge, "init", "--quiet", "-b", "main")
    git(forge, *FORGE_IDENTITY, "commit", "--quiet", "--allow-empty", "-m", "start")
    checkout = pods.slot.cwd / "product"
    git(pods.slot.cwd, "clone", "--quiet", str(forge), str(checkout))
    git(checkout, "checkout", "--quiet", "-b", "feat/one-checkout")
    monkeypatch.chdir(checkout)
    return checkout


class TestARunStartedInATicketsCheckoutWorksInIt:
    def test_the_run_works_in_the_provisioned_folder_and_leaves_its_work_there_uncommitted(
        self, ticket_checkout: Path
    ) -> None:
        head = git(ticket_checkout, "rev-parse", "HEAD")

        status = client.main(["python", "import os, pathlib; pathlib.Path('agent.txt').write_text(os.getcwd())"])

        assert status == 0
        assert (ticket_checkout / "agent.txt").read_text() == str(ticket_checkout.resolve())
        assert (git(ticket_checkout, "rev-parse", "HEAD"), git(ticket_checkout, "status", "--porcelain")) == (
            head,
            "?? agent.txt",
        )

    def test_the_signed_request_names_the_run_and_where_it_works_and_nothing_else(self) -> None:
        assert set(RunRequest.__annotations__) == {"target", "argv", "env", "cwd"}


class TestARunStartsUnderTheWorkspacesRoot:
    def test_a_client_started_outside_the_root_runs_its_child_at_the_root(self, tmp_path: Path) -> None:
        with running_slot() as slot:
            result = slot.client(
                "python",
                "import os; print(os.getcwd())",
                env={runner.CWD_ROOT_SETTING: str(slot.config.cwd_root)},
                cwd=tmp_path,
            )

        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == str(slot.config.cwd_root.resolve())

    def test_a_client_started_inside_the_root_keeps_its_own_directory(self) -> None:
        with running_slot() as slot:
            result = slot.client(
                "python",
                "import os; print(os.getcwd())",
                env={runner.CWD_ROOT_SETTING: str(slot.config.cwd_root)},
            )

        assert result.stdout.strip() == str(slot.cwd.resolve())


class TestAHungUpPeerCostsTheSlotNothing:
    def test_a_malformed_frame_after_admission_ends_the_child_and_releases_the_slot(self) -> None:
        accepted = threading.Event()

        def observe_frame(frame: protocol.Frame) -> None:
            assert frame == {"keepalive": True}
            ignore_frame(frame)
            accepted.set()

        with (
            patch("teatree.agent_sandbox.child.ignore_frame", side_effect=observe_frame),
            running_slot() as slot,
            socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer,
        ):
            pid_file = slot.cwd / "malformed-frame-child.pid"
            script = (
                "import os,time; from pathlib import Path; "
                f"Path({str(pid_file)!r}).write_text(str(os.getpid())); time.sleep(60)"
            )
            request = {"target": "python", "argv": [script], "env": {}, "cwd": str(slot.cwd)}
            peer.settimeout(10)
            peer.connect(str(slot.socket))
            nonce = bytes.fromhex(str(protocol.recv_frame(peer)[0]["nonce"]))
            signature = trust.sign(slot.keys.private, nonce + protocol.canonical(request))
            with Path(os.devnull).open("r+b") as streams:
                protocol.send_frame(
                    peer, {"signature": signature.hex(), "request": request}, fds=[streams.fileno()] * 3
                )
            deadline = time.monotonic() + 15
            while not pid_file.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            child_pid = int(pid_file.read_text())
            assert _alive(child_pid)

            protocol.send_frame(peer, {"keepalive": True})
            assert accepted.wait(timeout=5)
            assert _alive(child_pid)
            peer.sendall(b"\x00\x00\x00\x01[")

            assert protocol.recv_frame(peer)[0] == {"exit": 128 + signal.SIGTERM}
            assert slot.wait_until_gone()
        assert not _alive(child_pid)

    def test_a_peer_that_hangs_up_before_signing_does_not_stop_the_runner(self) -> None:
        with running_slot() as slot:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as impatient:
                impatient.connect(str(slot.socket))
                protocol.recv_frame(impatient)

            result = slot.client("python", "print('served anyway')")

        assert result.stdout.strip() == "served anyway"


class TestWhenTheClientGoesAway:
    def test_ending_the_client_kills_the_childs_whole_process_group(self) -> None:
        spawn_grandchild = (
            "import subprocess, sys, time, pathlib;"
            "g = subprocess.Popen(['sleep', '60']);"
            "pathlib.Path(sys.argv[1]).write_text(str(g.pid));"
            "time.sleep(60)"
        )
        with running_slot() as slot:
            pid_file = slot.cwd / "grandchild.pid"
            ending = subprocess.Popen(
                slot.client_command("python", spawn_grandchild, str(pid_file)),
                env=slot.client_environment(),
                cwd=slot.cwd,
            )
            deadline = time.monotonic() + 15
            while not pid_file.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            grandchild = int(pid_file.read_text(encoding="utf-8"))
            assert _alive(grandchild)

            ending.send_signal(signal.SIGTERM)
            ending.wait(timeout=10)
            assert slot.wait_until_gone()

        assert not _alive(grandchild)

    def test_a_stop_request_leaves_a_run_in_flight_to_the_worker_that_parks_it(self) -> None:
        with running_slot() as slot:
            parked = subprocess.Popen(
                slot.client_command("python", "print('ready', flush=True); import time; time.sleep(60)"),
                env=slot.client_environment(),
                cwd=slot.cwd,
                stdout=subprocess.PIPE,
                text=True,
            )
            assert parked.stdout is not None
            assert parked.stdout.readline().strip() == "ready"
            runner.stop_requested.set()
            try:
                with pytest.raises(subprocess.TimeoutExpired):
                    parked.wait(timeout=1.5)
                parked.send_signal(signal.SIGTERM)
                assert parked.wait(timeout=15) == -signal.SIGTERM
            finally:
                runner.stop_requested.clear()
                parked.stdout.close()
            assert slot.wait_until_gone()

    def test_a_child_that_ignores_term_is_killed_after_the_grace_period(self) -> None:
        stubborn = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('ready', flush=True); time.sleep(60)"
        with running_slot() as slot:
            ending = subprocess.Popen(
                slot.client_command("python", stubborn),
                env=slot.client_environment(),
                cwd=slot.cwd,
                stdout=subprocess.PIPE,
                text=True,
            )
            assert ending.stdout is not None
            assert ending.stdout.readline().strip() == "ready"

            ending.send_signal(signal.SIGTERM)
            ending.wait(timeout=10)
            ending.stdout.close()

            assert slot.wait_until_gone()


class TestTheRunnerAsTheContainersEntrypoint:
    @staticmethod
    def _start(root: Path) -> tuple[subprocess.Popen[str], Path]:
        slot_dir = root / "slot-1"
        slot_dir.mkdir()
        (root / "workspaces").mkdir()
        keys = trust.TrustKeys(private=root / "private" / "trust.key", public=root / "trust" / "worker.pub")
        keys.ensure()
        entrypoint = subprocess.Popen(
            [sys.executable, "-c", UNSEPARATED_ENTRYPOINT],
            env={
                "PATH": os.environ["PATH"],
                "PYTHONPATH": str(SRC),
                "TMPDIR": str(root),
                runner.CHILD_USER_SETTING: MY_ACCOUNT,
                "FACTORY_AGENT_RUNNER_DIR": str(slot_dir),
                "FACTORY_AGENT_TRUST_PUBLIC_KEY": str(keys.public),
                "FACTORY_AGENT_WORKSPACES_ROOT": str(root / "workspaces"),
            },
            text=True,
        )
        deadline = time.monotonic() + 15
        while not (slot_dir / "runner.sock").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        return entrypoint, keys.private

    @staticmethod
    def _client_command(root: Path, private_key: Path, *args: str) -> dict[str, object]:
        return {
            "args": [sys.executable, str(DIRECT_CLIENT), "shell", *args],
            "env": {
                "PATH": os.environ["PATH"],
                "PYTHONPATH": str(SRC),
                SOCKET_SETTING: str(root / "slot-1" / "runner.sock"),
                "FACTORY_AGENT_TRUST_PRIVATE_KEY": str(private_key),
                runner.CWD_ROOT_SETTING: str(root / "workspaces"),
            },
            "cwd": root / "workspaces",
        }

    def test_a_term_signal_during_a_run_leaves_the_run_to_its_worker_and_ends_the_runner_after_it(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sbx") as scratch:
            root = Path(scratch)
            entrypoint, private_key = self._start(root)
            running = subprocess.Popen(**self._client_command(root, private_key, "-c", "sleep 60"))
            deadline = time.monotonic() + 15
            while (root / "slot-1" / "runner.sock").exists() and time.monotonic() < deadline:
                time.sleep(0.05)  # the runner unlinks its socket once it admits the run

            entrypoint.send_signal(signal.SIGTERM)
            with pytest.raises(subprocess.TimeoutExpired):
                entrypoint.wait(timeout=1.5)
            running.send_signal(signal.SIGTERM)

            assert entrypoint.wait(timeout=15) == 0
            assert running.wait(timeout=15) == -signal.SIGTERM

    def test_it_serves_a_default_target_then_stops_on_term_during_its_linger(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sbx") as scratch:
            root = Path(scratch)
            entrypoint, private_key = self._start(root)
            served = subprocess.run(
                **self._client_command(root, private_key, "-c", "echo from the shell"),
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            entrypoint.send_signal(signal.SIGTERM)

            assert served.stdout.strip() == "from the shell"
            assert entrypoint.wait(timeout=15) == 0

    def test_it_stops_at_once_when_it_is_already_told_to(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(signal, "signal", lambda _signum, handler: handler(0, None))
        config = runner.RunnerConfig(
            slot_dir=tmp_path, public_key=tmp_path / "pub", targets={}, cwd_root=tmp_path, child_identity=None
        )

        assert runner.run(config) == 0
        runner.stop_requested.clear()


class TestTheWorkersVersionProbe:
    def test_asking_the_cli_for_its_version_runs_the_local_binary_and_spends_no_slot(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
    ) -> None:
        binary = tmp_path / "bin" / "claude"
        binary.parent.mkdir()
        binary.write_text('#!/bin/sh\necho "claude 9.9 $*"\n', encoding="utf-8")
        binary.chmod(0o755)
        monkeypatch.setenv("PATH", f"{binary.parent}:{os.environ['PATH']}")

        status = client.main(["claude", "--version"])

        assert status == 0
        assert capfd.readouterr().out.strip() == "claude 9.9 --version"


class TestTheWorkersClientReachesTheRunnerWithTheRunsGrantAndNothingElse:
    def test_the_grant_and_the_model_login_arrive_and_the_factory_secrets_do_not(self) -> None:
        with running_slot(targets={"claude": (sys.executable, "-c", PROBE_ENV)}) as slot:
            result = slot.client(
                "claude",
                env={
                    **FACTORY_SECRETS,
                    "ANTHROPIC_API_KEY": "model-login",
                    "FACTORY_AGENT_RUN_TOKEN": "run-token",
                    "FACTORY_AGENT_RUN_CONTEXT": "/run/factory-agent-runs/context/ticket-1/run_context.json",
                },
            )

        seen = child_environment(result)
        assert result.returncode == 0, result.stderr
        assert seen["FACTORY_AGENT_RUN_TOKEN"] == "run-token"
        assert seen["FACTORY_AGENT_RUN_CONTEXT"].endswith("run_context.json")
        assert seen["ANTHROPIC_API_KEY"] == "model-login"
        assert not set(FACTORY_SECRETS) & set(seen)
