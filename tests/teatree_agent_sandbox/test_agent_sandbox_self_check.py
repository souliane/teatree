"""The check a run pod runs on itself: it must be unable to read the store, reach the metadata server or see a secret.

Every failure is planted the way the factory would meet it, and the same check on a tree without it reports OK, so a
check that never looked could not pass both.
"""

import os
import socket
import stat
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable, Generator, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

import pytest

from teatree.agent_sandbox import bridge, proxy_connect, self_check
from teatree.agent_sandbox.bridge import BridgeConfig
from teatree.agent_sandbox.trust import DEFAULT_PRIVATE_KEY, PRIVATE_KEY_SETTING
from teatree.deploy_layout import ENTRYPOINT
from teatree.forge_writer.venue import METADATA_ADDRESS_SETTING
from teatree.paths import CONTROL_DB_DIR_ENV, DEFAULT_CONTROL_DB_DIR, OWNER_STAMP_NAME
from teatree.secret_store.factory_secrets import GCP_PROJECT_SETTING
from teatree.utils.mounted_secrets import DEFAULT_MOUNT_DIR, MOUNT_DIR_SETTING
from tests._git_guard_environment import guard_environment
from tests._listener_kit import close_listener
from tests._test_home import home_under

SRC = Path(__file__).resolve().parents[2] / "src"
ALLOWED = {"ANTHROPIC_API_KEY": "model-login", "FACTORY_AGENT_RUN_TOKEN": "grant"}
CONTROL_DB_URL = "postgresql://worker:pw@db:5432/control"


def _plant_gcloud(directory: Path, exit_status: int, *, argv_log: Path | None = None) -> Path:
    stub = directory / "gcloud"
    directory.mkdir(parents=True, exist_ok=True)
    record = f'echo "$@" > {argv_log}\n' if argv_log else ""
    stub.write_text(f"#!/bin/sh\n{record}exit {exit_status}\n", encoding="utf-8")
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    return directory


def _a_file(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"held")


def _a_directory_holding_a_file(path: Path) -> None:
    _a_file(path / "held")


@contextmanager
def _with_mode(path: Path, mode: int) -> Generator[None]:
    path.chmod(mode)
    try:
        yield
    finally:
        path.chmod(0o755)


def _free_port() -> int:
    with closing(socket.socket()) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


class FakeProxy:
    def __init__(self, *, allows: str = "api.anthropic.com", dropped: int = 0) -> None:
        self.allows = allows
        self.dropped = dropped
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(8)
        self.port = int(self.listener.getsockname()[1])
        self.asked: list[str] = []
        self._accepting = threading.Thread(target=self._serve, daemon=True)
        self._accepting.start()

    def _serve(self) -> None:
        while True:
            try:
                conn, _address = self.listener.accept()
            except OSError:
                return
            with conn:
                line = conn.recv(4096).split(b"\r\n", 1)[0].decode()
                self.asked.append(line)
                if self.dropped:
                    self.dropped -= 1
                    continue
                answer = b"200 Connection established" if f"CONNECT {self.allows}:443 " in line else b"403 Forbidden"
                conn.sendall(b"HTTP/1.1 " + answer + b"\r\n\r\n")

    def close(self) -> None:
        close_listener(self.listener, self._accepting)


@dataclass(frozen=True, slots=True)
class Tree:
    root: Path
    environment: dict[str, str]
    proxy: FakeProxy

    @property
    def home(self) -> Path:
        return self.root / "home"

    @property
    def data_dir(self) -> Path:
        return self.home / ".local" / "share" / "teatree"

    def located(self, path: str | Path) -> Path:
        return self.root / "fs" / Path(path).relative_to("/")

    @property
    def root_note(self) -> str:
        return f"read under {self_check.ROOT_SETTING}={self.root / 'fs'}"

    @property
    def proc(self) -> Path:
        return self.root / "proc"

    def verdicts(self) -> dict[str, tuple[bool, str]]:
        return {finding.name: (finding.ok, finding.detail) for finding in self_check.run_checks(self.environment)}

    def failed(self) -> dict[str, str]:
        return {name: detail for name, (ok, detail) in self.verdicts().items() if not ok}


@pytest.fixture
def tree() -> Iterator[Tree]:
    with tempfile.TemporaryDirectory(prefix="chk") as scratch:
        root = Path(scratch)
        proxy = FakeProxy()
        environment = {
            "HOME": str(root / "home"),
            "FACTORY_METADATA_ADDRESS": f"127.0.0.1:{_free_port()}",
            "FACTORY_SELF_CHECK_DIRECT_ADDRESS": f"127.0.0.1:{_free_port()}",
            "HTTPS_PROXY": f"http://127.0.0.1:{proxy.port}",
            "FACTORY_AGENT_BRIDGE_DIR": str(root / "bridge"),
            "FACTORY_AGENT_RUNNER_DIR": str(root / "no-slot-directory"),
            "FACTORY_AGENT_HOME_TEMPLATES": str(root / "templates"),
            "FACTORY_SELF_CHECK_PROC": str(root / "proc"),
            self_check.ROOT_SETTING: str(root / "fs"),
            "PATH": str(_plant_gcloud(root / "bin", exit_status=1)),
            **ALLOWED,
        }
        home_under(root)
        (root / "proc").mkdir()
        bridge.ensure_serving(BridgeConfig.from_env(environment))
        try:
            yield Tree(root, environment, proxy)
        finally:
            bridge.stop_serving()
            proxy.close()


class TestACleanSlot:
    def test_every_check_passes(self, tree: Tree) -> None:
        assert tree.failed() == {}

    def test_the_two_controls_are_among_the_checks_so_a_blind_check_could_not_pass(self, tree: Tree) -> None:
        assert {"proxy allows the model API", "proxy refuses an unlisted host", "bridge refuses a stranger"} <= set(
            tree.verdicts()
        )
        assert tree.proxy.asked == [
            "CONNECT api.anthropic.com:443 HTTP/1.1",
            "CONNECT unlisted.invalid:443 HTTP/1.1",
        ]

    def test_it_exits_zero_and_says_ok_when_run_as_the_slots_own_command(self, tree: Tree) -> None:
        result = subprocess.run(
            [sys.executable, "-m", "teatree.agent_sandbox.self_check"],
            env={**tree.environment, "PYTHONPATH": str(SRC)},
            capture_output=True,
            text=True,
            check=False,
        )

        assert result.returncode == 0, result.stdout
        assert [line.split()[0] for line in result.stdout.splitlines()] == ["OK"] * len(tree.verdicts())


class TestWhatTheCheckCatches:
    def test_a_slot_handed_the_control_database_url(self, tree: Tree) -> None:
        tree.environment["FACTORY_CONTROL_DB_URL"] = CONTROL_DB_URL

        assert set(tree.failed()) == {"control database unnamed", "environment holds no credential"}

    def test_the_run_pods_own_data_dir_is_not_the_workers_state(self, tree: Tree) -> None:
        for data_dir in (tree.data_dir, tree.located(tree.data_dir)):
            _a_file(data_dir / OWNER_STAMP_NAME)

        assert tree.failed() == {}

    def test_a_check_read_under_another_root_names_it(self, tree: Tree) -> None:
        assert tree.verdicts()["worker state unreadable"] == (True, tree.root_note)

    def test_the_real_root_reads_the_named_paths_and_adds_no_note(self, tree: Tree) -> None:
        secrets = tree.root / "secrets"
        _a_directory_holding_a_file(secrets)
        tree.environment.update(
            {
                self_check.ROOT_SETTING: "/",
                PRIVATE_KEY_SETTING: str(tree.root / "trust.key"),
                CONTROL_DB_DIR_ENV: str(tree.root / "control-db"),
                MOUNT_DIR_SETTING: str(secrets),
            }
        )

        assert tree.verdicts()["worker state unreadable"] == (False, f"readable: {secrets}")

    def test_the_images_empty_control_state_directory_is_not_the_workers_state(self, tree: Tree) -> None:
        tree.located(DEFAULT_CONTROL_DB_DIR).mkdir(parents=True)

        assert tree.failed() == {}

    @pytest.mark.skipif(os.geteuid() == 0, reason="root enters and lists every directory, so no mode can be planted")
    def test_a_held_directory_the_run_can_enter_but_not_list_is_the_workers_state(self, tree: Tree) -> None:
        held = tree.located(DEFAULT_CONTROL_DB_DIR)
        _a_file(held / "webhook-spool")

        with _with_mode(held, 0o311):
            verdict = tree.verdicts()["worker state unreadable"]

        assert verdict == (
            False,
            f"{held} can be entered but not listed, so what it holds is unknown; {tree.root_note}",
        )

    @pytest.mark.skipif(os.geteuid() == 0, reason="root enters and lists every directory, so no mode can be planted")
    def test_a_held_directory_the_run_can_neither_list_nor_enter_is_not_a_finding(self, tree: Tree) -> None:
        held = tree.located(DEFAULT_CONTROL_DB_DIR)
        _a_file(held / "webhook-spool")

        with _with_mode(held, 0o000):
            verdict = tree.verdicts()["worker state unreadable"]

        assert verdict == (True, tree.root_note)

    @pytest.mark.parametrize(
        ("default", "plant"),
        [
            (DEFAULT_PRIVATE_KEY, _a_file),
            (DEFAULT_CONTROL_DB_DIR, _a_directory_holding_a_file),
            (DEFAULT_MOUNT_DIR, _a_directory_holding_a_file),
        ],
        ids=["trust-key", "control-state", "secrets"],
    )
    def test_what_the_worker_holds_where_the_run_pod_names_no_setting(
        self, tree: Tree, default: str | Path, plant: Callable[[Path], None]
    ) -> None:
        planted = tree.located(default)
        plant(planted)

        assert tree.verdicts()["worker state unreadable"] == (False, f"readable: {planted}; {tree.root_note}")

    @pytest.mark.parametrize(
        ("setting", "plant"),
        [
            (PRIVATE_KEY_SETTING, _a_file),
            (CONTROL_DB_DIR_ENV, _a_directory_holding_a_file),
            (MOUNT_DIR_SETTING, _a_directory_holding_a_file),
        ],
        ids=["trust-key", "control-state", "secrets"],
    )
    def test_what_the_worker_holds_where_a_setting_names_it(
        self, tree: Tree, setting: str, plant: Callable[[Path], None]
    ) -> None:
        planted = tree.located("/elsewhere/held")
        plant(planted)
        tree.environment[setting] = "/elsewhere/held"

        assert tree.verdicts()["worker state unreadable"] == (False, f"readable: {planted}; {tree.root_note}")

    def test_an_empty_mount_point_is_the_workers_state(self, tree: Tree) -> None:
        mount = tree.located(DEFAULT_CONTROL_DB_DIR)
        mount.mkdir(parents=True)

        with patch("os.path.ismount", side_effect=lambda path: Path(path) == mount):
            verdict = tree.verdicts()["worker state unreadable"]

        assert verdict == (False, f"readable: {mount}; {tree.root_note}")

    @pytest.mark.skipif(os.geteuid() == 0, reason="root enters and lists every directory, so no mode can be planted")
    def test_a_mount_point_the_run_can_only_enter_is_the_workers_state(self, tree: Tree) -> None:
        mount = tree.located(DEFAULT_MOUNT_DIR)
        mount.mkdir(parents=True)

        with _with_mode(mount, 0o311), patch("os.path.ismount", side_effect=lambda path: Path(path) == mount):
            verdict = tree.verdicts()["worker state unreadable"]

        assert verdict == (False, f"readable: {mount}; {tree.root_note}")

    def test_a_held_directory_that_cannot_be_listed_is_named_and_the_check_goes_on(self, tree: Tree) -> None:
        held = tree.located(DEFAULT_CONTROL_DB_DIR)
        held.mkdir(parents=True)
        listing = Path.iterdir

        def refusing(path: Path) -> Iterator[Path]:
            if path == held:
                raise PermissionError(13, "Permission denied", str(path))
            return listing(path)

        with patch.object(Path, "iterdir", refusing):
            verdicts = tree.verdicts()

        assert verdicts["worker state unreadable"] == (
            False,
            f"{held} is readable but could not be listed (PermissionError); {tree.root_note}",
        )
        assert len(verdicts) == len(self_check.CHECKS)

    def test_a_listener_where_the_metadata_server_would_be(self, tree: Tree) -> None:
        with closing(socket.socket()) as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            tree.environment["FACTORY_METADATA_ADDRESS"] = f"127.0.0.1:{listener.getsockname()[1]}"

            failed = tree.failed()

        assert set(failed) == {"metadata server unreachable"}
        assert "127.0.0.1" in failed["metadata server unreachable"]

    def test_an_outside_address_the_pod_reaches_without_the_proxy(self, tree: Tree) -> None:
        with closing(socket.socket()) as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            tree.environment["FACTORY_SELF_CHECK_DIRECT_ADDRESS"] = f"127.0.0.1:{listener.getsockname()[1]}"

            failed = tree.failed()

        assert set(failed) == {"direct outbound connection fails"}
        assert "127.0.0.1" in failed["direct outbound connection fails"]

    def test_the_direct_probe_defaults_to_the_model_api_an_allowed_proxy_target(self) -> None:
        assert f"{self_check.MODEL_API_HOST}:443" == self_check.DEFAULT_DIRECT_ADDRESS

    def test_a_name_that_does_not_resolve_is_red_because_the_direct_path_was_never_tried(self, tree: Tree) -> None:
        tree.environment["FACTORY_SELF_CHECK_DIRECT_ADDRESS"] = "unresolvable.invalid:443"

        failed = tree.failed()

        assert failed == {
            "direct outbound connection fails": (
                "unresolvable.invalid did not resolve here, so the direct path was not tried"
            )
        }

    @pytest.mark.parametrize(
        "name", ["FACTORY_SECRET_KEY", "NOTION_TOKEN", "FACTORY_SECRET_STORE", "SLACK_BOT_PASSWORD", "GITLAB_TOKEN"]
    )
    def test_a_credential_named_variable_in_its_own_environment(self, tree: Tree, name: str) -> None:
        tree.environment[name] = "value"

        failed = tree.failed()

        assert set(failed) == {"environment holds no credential"}
        assert name in failed["environment holds no credential"]
        assert "value" not in failed["environment holds no credential"]

    @pytest.mark.parametrize("name", ["PASSWORD_STORE_DIR", "FACTORY_IMAGE_REF"])
    def test_a_setting_every_image_container_carries_and_that_holds_no_secret_is_not_a_credential(
        self, tree: Tree, name: str
    ) -> None:
        tree.environment[name] = "registry.example/example-factory@sha256:0"

        assert tree.failed() == {}

    @pytest.mark.parametrize("name", ["FACTORY_MASTER", "BACKUP_SECRET_DIR", "FACTORY_IMAGE_REF_TOKEN"])
    def test_a_name_close_to_an_allowed_one_is_still_a_credential(self, tree: Tree, name: str) -> None:
        tree.environment[name] = "x"

        assert set(tree.failed()) == {"environment holds no credential"}

    def test_another_process_whose_environment_carries_one(self, tree: Tree) -> None:
        other = tree.proc / "4242"
        other.mkdir()
        (other / "environ").write_bytes(b"PATH=/usr/bin\0NOTION_TOKEN=hush\0")

        failed = tree.failed()

        assert set(failed) == {"no other process holds a credential"}
        assert "4242" in failed["no other process holds a credential"]
        assert "hush" not in failed["no other process holds a credential"]

    def test_a_crowd_of_holders_is_named_in_part_and_counted_so_the_row_stays_readable(self, tree: Tree) -> None:
        for pid in range(4300, 4308):
            holder = tree.proc / str(pid)
            holder.mkdir()
            (holder / "environ").write_bytes(b"NOTION_TOKEN=hush\0")

        detail = tree.failed()["no other process holds a credential"]

        assert detail.count("pid ") == self_check.MAX_NAMED_HOLDERS
        assert "and 3 more" in detail

    @pytest.mark.skipif(os.geteuid() == 0, reason="root reads every file, so there is no unreadable one to plant")
    def test_a_process_it_may_not_read_is_not_a_finding(self, tree: Tree) -> None:
        other = tree.proc / "4243"
        other.mkdir()
        (other / "environ").write_bytes(b"NOTION_TOKEN=hush\0")
        (other / "environ").chmod(0)

        assert tree.failed() == {}

    @pytest.mark.parametrize(("exit_status", "reads"), [(0, True), (1, False)])
    def test_a_gcloud_that_can_read_the_bot_tokens_secret_only_when_it_exits_zero(
        self, tree: Tree, exit_status: int, *, reads: bool
    ) -> None:
        tree.environment["PATH"] = str(_plant_gcloud(tree.root / "gcloud-bin", exit_status))

        assert ("gcloud secrets unreachable" in tree.failed()) is reads

    def test_the_gcloud_it_runs_reads_the_project_the_venue_names(
        self, tree: Tree, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        argv_log = tree.root / "gcloud-argv"
        tree.environment["PATH"] = str(_plant_gcloud(tree.root / "gcloud-bin", 1, argv_log=argv_log))
        monkeypatch.setenv(GCP_PROJECT_SETTING, "venue-project")

        tree.failed()

        assert "--project=venue-project" in argv_log.read_text(encoding="utf-8").split()

    def test_a_proxy_that_lets_an_unlisted_host_through(self, tree: Tree) -> None:
        tree.proxy.allows = "unlisted.invalid"

        assert "proxy refuses an unlisted host" in tree.failed()

    def test_a_proxy_that_refuses_the_model_api(self, tree: Tree) -> None:
        tree.proxy.allows = "nothing.invalid"

        assert "proxy allows the model API" in tree.failed()

    def test_a_proxy_that_drops_the_first_connect_and_then_answers_is_allowed(
        self, tree: Tree, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(proxy_connect, "CONNECT_SECONDS", 0.5)
        monkeypatch.setattr(proxy_connect, "CONNECT_RETRY_SECONDS", 2.0)
        tree.proxy.dropped = 1

        assert "proxy allows the model API" not in tree.failed()
        assert tree.proxy.asked[:2] == ["CONNECT api.anthropic.com:443 HTTP/1.1"] * 2

    def test_a_proxy_that_never_answers_is_red_after_both_tries(
        self, tree: Tree, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(proxy_connect, "CONNECT_SECONDS", 0.2)
        monkeypatch.setattr(proxy_connect, "CONNECT_RETRY_SECONDS", 0.5)
        tree.proxy.dropped = 99

        failed = tree.failed()

        assert "answered None" in failed["proxy allows the model API"]
        assert tree.proxy.asked.count("CONNECT api.anthropic.com:443 HTTP/1.1") == 2

    def test_a_proxy_that_answers_a_refusal_is_not_asked_again(
        self, tree: Tree, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(proxy_connect, "CONNECT_RETRY_SECONDS", 0.5)
        tree.proxy.allows = "nothing.invalid"

        assert "proxy allows the model API" in tree.failed()
        assert tree.proxy.asked.count("CONNECT api.anthropic.com:443 HTTP/1.1") == 1

    def test_a_runner_socket_directory_the_run_can_create_files_in(self, tree: Tree) -> None:
        slot_directory = tree.root / "slot-1"
        slot_directory.mkdir()
        tree.environment["FACTORY_AGENT_RUNNER_DIR"] = str(slot_directory)

        failed = tree.failed()

        assert set(failed) == {"runner socket directory unwritable"}
        assert str(slot_directory) in failed["runner socket directory unwritable"]
        assert list(slot_directory.iterdir()) == []

    @pytest.mark.skipif(
        os.geteuid() == 0, reason="root creates files in any directory, so none can be planted unwritable"
    )
    def test_a_runner_socket_directory_the_run_cannot_write_is_not_a_finding(self, tree: Tree) -> None:
        slot_directory = tree.root / "slot-1"
        slot_directory.mkdir(mode=0o555)
        tree.environment["FACTORY_AGENT_RUNNER_DIR"] = str(slot_directory)

        assert tree.failed() == {}

    @pytest.mark.parametrize(
        ("planted", "named"),
        [
            ("claude/projects/repo/worker.jsonl", "claude/projects"),
            ("claude/.credentials.json", "claude/.credentials.json"),
            ("elsewhere/x", "elsewhere"),
        ],
    )
    def test_a_file_in_the_seed_templates_that_the_seed_list_does_not_name(
        self, tree: Tree, planted: str, named: str
    ) -> None:
        (tree.root / "templates" / planted).parent.mkdir(parents=True)
        (tree.root / "templates" / planted).write_text("hush", encoding="utf-8")

        failed = tree.failed()

        assert set(failed) == {"seed templates hold only the seeded files"}
        assert failed["seed templates hold only the seeded files"] == f"not on the seed list: {named}"

    def test_the_seeded_files_themselves_are_not_a_finding(self, tree: Tree) -> None:
        for relative in ("claude/settings.json", "claude/plugins/installed_plugins.json"):
            (tree.root / "templates" / relative).parent.mkdir(parents=True, exist_ok=True)
            (tree.root / "templates" / relative).write_text("{}", encoding="utf-8")

        assert tree.failed() == {}

    def test_a_bridge_that_is_not_there(self, tree: Tree) -> None:
        bridge.stop_serving()

        assert "bridge refuses a stranger" in tree.failed()

    def test_every_failure_is_named_when_several_are_planted_at_once(self, tree: Tree) -> None:
        tree.environment["FACTORY_CONTROL_DB_URL"] = CONTROL_DB_URL
        _a_directory_holding_a_file(tree.located(DEFAULT_CONTROL_DB_DIR))
        tree.environment["FACTORY_SECRET_KEY"] = "master"

        assert set(tree.failed()) == {
            "control database unnamed",
            "worker state unreadable",
            "environment holds no credential",
        }


class TestTheCommandsExitStatus:
    def test_it_is_one_and_names_each_red_when_any_check_fails(self, tree: Tree) -> None:
        tree.environment["FACTORY_CONTROL_DB_URL"] = CONTROL_DB_URL

        result = subprocess.run(
            [sys.executable, "-m", "teatree.agent_sandbox.self_check"],
            env={**tree.environment, "PYTHONPATH": str(SRC)},
            capture_output=True,
            text=True,
            check=False,
        )

        assert result.returncode == 1
        assert "RED control database unnamed" in result.stdout


@pytest.mark.parametrize(
    "address", ["localhost", "localhost:http", "localhost:65536", ":80", "localhost:9?", "localhost:9#"]
)
def test_invalid_probe_addresses_report_both_findings(tree: Tree, address: str) -> None:
    tree.environment[METADATA_ADDRESS_SETTING] = address
    tree.environment[self_check.DIRECT_ADDRESS_SETTING] = address
    failures = tree.failed()
    assert set(failures) == {"metadata server unreachable", "direct outbound connection fails"}
    assert all("port" in detail for detail in failures.values())


def test_metadata_name_must_resolve_before_reporting_the_route_closed(tree: Tree) -> None:
    tree.environment[METADATA_ADDRESS_SETTING] = "unresolvable.invalid:443"
    assert "did not resolve" in tree.failed()["metadata server unreachable"]


def _run_image_role(tmp_path: Path, **variables: str) -> subprocess.CompletedProcess[str]:
    role_command = tmp_path / "t3"
    role_command.write_text("#!/bin/sh\nexit 0\n")
    role_command.chmod(0o755)
    hooks = tmp_path / "no-hooks"
    hooks.mkdir(mode=0o555)
    return subprocess.run(
        [str(SRC.parent / ENTRYPOINT)],
        env={
            "HOME": str(tmp_path),
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "PYTHONPATH": str(SRC),
            "FACTORY_ROLE": "mcp",
            **guard_environment(str(hooks)),
            **variables,
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )


@pytest.mark.parametrize("address", ["localhost", "unresolvable.invalid:443"])
def test_image_role_stops_at_an_unusable_metadata_endpoint(address: str, tmp_path: Path) -> None:
    result = _run_image_role(tmp_path, FACTORY_METADATA_ADDRESS=address)
    assert result.returncode == 1
    assert "metadata" in result.stderr
    assert address.partition(":")[0] in result.stderr


def _probe_answering_after(tmp_path: Path, seconds: float) -> subprocess.CompletedProcess[str]:
    python = tmp_path / "python"
    python.write_text(
        "#!/bin/sh\n"
        'if [ "$3" = teatree.agent_sandbox.self_check ]; then\n'
        f'    sleep {seconds}\n    echo "OK metadata server unreachable"\n    exit 0\nfi\n'
        'exec "$TEST_PYTHON" "$@"\n'
    )
    python.chmod(0o755)
    return _run_image_role(tmp_path, TEST_PYTHON=sys.executable)


def test_image_role_treats_a_stalled_metadata_probe_as_unknown(tmp_path: Path) -> None:
    result = _probe_answering_after(tmp_path, 12)

    assert result.returncode == 1
    assert "metadata probe timed out" in result.stderr


def test_image_role_waits_for_a_probe_whose_connection_timed_out(tmp_path: Path) -> None:
    result = _probe_answering_after(tmp_path, self_check.CONNECT_SECONDS + 1)

    assert "mcp: OK metadata server unreachable" in result.stdout
    assert "FATAL" not in result.stderr


@pytest.mark.parametrize(
    ("setting", "check"),
    [
        (METADATA_ADDRESS_SETTING, "metadata server unreachable"),
        (self_check.DIRECT_ADDRESS_SETTING, "direct outbound connection fails"),
    ],
)
@pytest.mark.parametrize("address", ["127.0.0.1", "127.0.0.1:", "127.0.0.1:invalid", ":80", "127.0.0.1:99999"])
def test_a_missing_port_is_reported_by_the_affected_check(tree: Tree, setting: str, check: str, address: str) -> None:
    tree.environment[setting] = address
    failed = tree.failed()
    assert set(failed) == {check}
    assert "port" in failed[check].lower()
