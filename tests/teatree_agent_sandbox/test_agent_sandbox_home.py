"""A slot's tmpfs home is seeded from a templates volume that holds only a fixed list of the reconciled files."""

import ast
import errno
import os
import pwd
import subprocess
import sys
from pathlib import Path
from typing import Unpack

import pytest

from teatree.agent_sandbox import run_boot, runner
from teatree.agent_sandbox.home import SEEDS, TEMPLATES_SETTING, seed_home, stage_templates
from teatree.agent_sandbox.identity import ChildIdentity, PopenIdentity
from teatree.core.cleanup.peer_tables import PeerReading, own_pod_name, read_fresh


def _templates(root: Path) -> Path:
    templates = root / "templates"
    (templates / "claude" / "plugins").mkdir(parents=True)
    (templates / "claude" / "plugins" / "installed_plugins.json").write_text("{}", encoding="utf-8")
    (templates / "claude" / "settings.json").write_text('{"model": "x"}', encoding="utf-8")
    (templates / "claude" / ".claude.json").write_text("{}", encoding="utf-8")
    (templates / "claude" / "projects").mkdir()
    (templates / "claude" / "projects" / "transcript.jsonl").write_text("secret transcript", encoding="utf-8")
    (templates / "claude" / "session-env").mkdir()
    (templates / "agents" / "skills" / "ac-python").mkdir(parents=True)
    (templates / "agents" / "skills" / "ac-python" / "SKILL.md").write_text("skill", encoding="utf-8")
    (templates / "claude" / "skills").mkdir()
    (templates / "claude" / "skills" / "ac-python").symlink_to("../../.agents/skills/ac-python")
    (templates / "agents" / "teatree-skills" / "sourced").mkdir(parents=True)
    (templates / "agents" / "teatree-skills" / "sourced" / "SKILL.md").write_text("sourced", encoding="utf-8")
    return templates


def _tree(root: Path) -> dict[str, str]:
    return {
        str(path.relative_to(root)): f"-> {path.readlink()}" if path.is_symlink() else path.read_text(encoding="utf-8")
        for path in sorted(root.rglob("*"))
        if path.is_symlink() or path.is_file()
    }


class TestSeedHome:
    def test_the_listed_files_and_directories_arrive_with_their_symlinks_intact(self, tmp_path: Path) -> None:
        home = tmp_path / "slot-home"
        home.mkdir()

        seed_home(_templates(tmp_path), home)

        assert (home / ".claude" / "settings.json").read_text(encoding="utf-8") == '{"model": "x"}'
        assert (home / ".claude" / "plugins" / "installed_plugins.json").exists()
        assert (home / ".agents" / "skills" / "ac-python" / "SKILL.md").exists()
        assert (home / ".claude" / "skills" / "ac-python").readlink() == Path("../../.agents/skills/ac-python")
        assert (home / ".agents" / "teatree-skills" / "sourced" / "SKILL.md").read_text(encoding="utf-8") == "sourced"

    def test_a_second_seed_over_a_home_that_survived_leaves_the_same_tree(self, tmp_path: Path) -> None:
        templates, home = _templates(tmp_path), tmp_path / "slot-home"
        home.mkdir()
        seed_home(templates, home)
        first = _tree(home)

        seed_home(templates, home)

        assert _tree(home) == first

    def test_a_stale_file_or_link_at_a_template_path_is_replaced_and_never_written_through(
        self, tmp_path: Path
    ) -> None:
        templates, home, outside = _templates(tmp_path), tmp_path / "slot-home", tmp_path / "outside.json"
        outside.write_text("not ours", encoding="utf-8")
        (home / ".claude" / "skills").mkdir(parents=True)
        (home / ".claude" / "settings.json").symlink_to(outside)
        (home / ".claude" / "skills" / "ac-python").write_text("stale", encoding="utf-8")
        (home / ".agents" / "skills").mkdir(parents=True)
        (home / ".agents" / "skills" / "ac-python").symlink_to(tmp_path)

        seed_home(templates, home)

        assert (home / ".claude" / "settings.json").read_text(encoding="utf-8") == '{"model": "x"}'
        assert not (home / ".claude" / "settings.json").is_symlink()
        assert outside.read_text(encoding="utf-8") == "not ours"
        assert (home / ".claude" / "skills" / "ac-python").readlink() == Path("../../.agents/skills/ac-python")
        assert (home / ".agents" / "skills" / "ac-python" / "SKILL.md").read_text(encoding="utf-8") == "skill"
        assert not (tmp_path / "SKILL.md").exists()

    def test_files_the_templates_do_not_name_survive_a_seed(self, tmp_path: Path) -> None:
        templates, home = _templates(tmp_path), tmp_path / "slot-home"
        (home / ".claude" / "skills" / "mine").mkdir(parents=True)
        (home / ".claude" / "skills" / "mine" / "SKILL.md").write_text("user skill", encoding="utf-8")
        (home / ".claude" / "notes.txt").write_text("user note", encoding="utf-8")

        seed_home(templates, home)
        seed_home(templates, home)

        assert (home / ".claude" / "skills" / "mine" / "SKILL.md").read_text(encoding="utf-8") == "user skill"
        assert (home / ".claude" / "notes.txt").read_text(encoding="utf-8") == "user note"

    @pytest.mark.parametrize("unlisted", [".claude/projects", ".claude/session-env"])
    def test_transcripts_and_session_state_are_never_copied(self, tmp_path: Path, unlisted: str) -> None:
        home = tmp_path / "slot-home"
        home.mkdir()

        seed_home(_templates(tmp_path), home)

        assert not (home / unlisted).exists()

    def test_a_template_that_is_absent_seeds_only_the_git_identity_and_is_not_an_error(self, tmp_path: Path) -> None:
        home = tmp_path / "slot-home"
        home.mkdir()

        seed_home(tmp_path / "no-templates", home)

        assert {entry.name for entry in home.iterdir()} == {".gitconfig"}

    def test_it_trusts_the_shared_checkouts_names_no_identity_and_stores_no_credential(self, tmp_path: Path) -> None:
        home = tmp_path / "slot-home"
        home.mkdir()

        seed_home(tmp_path / "no-templates", home)

        gitconfig = (home / ".gitconfig").read_text(encoding="utf-8")
        assert "[user]" not in gitconfig
        assert "directory = *" in gitconfig
        assert "oauth2:" not in gitconfig, "a stored credential URL"

    def test_a_raw_git_that_needs_a_forge_login_is_told_to_use_t3_and_is_given_none(self, tmp_path: Path) -> None:
        home = tmp_path / "slot-home"
        home.mkdir()
        seed_home(tmp_path / "no-templates", home)

        asked = subprocess.run(
            ["git", "credential", "fill"],
            input="protocol=https\nhost=gitlab.com\npath=example-group/example-product.git\n\n",
            env={"PATH": os.environ["PATH"], "HOME": str(home), "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"},
            capture_output=True,
            text=True,
            check=False,
        )

        assert asked.returncode != 0
        assert "t3 push" in asked.stderr
        assert "fetch-refs" in asked.stderr
        assert "password=" not in asked.stdout


def _a_whole_home(root: Path) -> Path:
    home = root / "worker-home"
    (home / ".claude" / "projects" / "repo").mkdir(parents=True)
    (home / ".claude" / "projects" / "repo" / "transcript.jsonl").write_text("worker-era transcript", encoding="utf-8")
    (home / ".claude" / "session-env").mkdir()
    (home / ".claude" / ".credentials.json").write_text('{"token": "hush"}', encoding="utf-8")
    (home / ".claude" / "settings.json").write_text('{"model": "x"}', encoding="utf-8")
    (home / ".claude" / ".claude.json").write_text("{}", encoding="utf-8")
    (home / ".claude" / "plugins").mkdir()
    (home / ".claude" / "plugins" / "installed_plugins.json").write_text("{}", encoding="utf-8")
    (home / ".claude" / "skills").mkdir()
    (home / ".claude" / "skills" / "ac-python").symlink_to("../../.agents/skills/ac-python")
    (home / ".agents" / "skills" / "ac-python").mkdir(parents=True)
    (home / ".agents" / "skills" / "ac-python" / "SKILL.md").write_text("skill", encoding="utf-8")
    return home


def _files_under(root: Path) -> set[str]:
    return {str(path.relative_to(root)) for path in root.rglob("*") if path.is_file() or path.is_symlink()}


class TestStagingTheTemplates:
    def test_only_the_files_a_slot_is_seeded_with_reach_the_volume_the_slots_mount(self, tmp_path: Path) -> None:
        templates = tmp_path / "templates"

        stage_templates(_a_whole_home(tmp_path), templates)

        assert _files_under(templates) == {
            "claude/settings.json",
            "claude/.claude.json",
            "claude/plugins/installed_plugins.json",
            "claude/skills/ac-python",
            "agents/skills/ac-python/SKILL.md",
        }
        assert {entry.name for entry in templates.iterdir()} == set(SEEDS)

    def test_a_second_staging_drops_what_the_home_no_longer_has_and_what_the_listing_never_had(
        self, tmp_path: Path
    ) -> None:
        templates = tmp_path / "templates"
        home = _a_whole_home(tmp_path)
        stage_templates(home, templates)
        (templates / "claude" / "projects").mkdir()
        (templates / "claude" / "projects" / "left-behind.jsonl").write_text("an earlier copy", encoding="utf-8")
        (templates / "stray-file").write_text("x", encoding="utf-8")
        (home / ".claude" / "settings.json").unlink()

        stage_templates(home, templates)

        assert "claude/settings.json" not in _files_under(templates)
        assert not (templates / "claude" / "projects").exists()
        assert not (templates / "stray-file").exists()

    def test_a_staging_that_fails_part_way_leaves_the_previous_templates_whole(self, tmp_path: Path) -> None:
        templates = tmp_path / "templates"
        home = _a_whole_home(tmp_path)
        stage_templates(home, templates)
        before = _files_under(templates)
        (home / ".claude" / ".claude.json").unlink()
        (home / ".claude" / ".claude.json").symlink_to(tmp_path / "gone")

        with pytest.raises(FileNotFoundError):
            stage_templates(home, templates)

        assert _files_under(templates) == before
        assert (templates / "claude" / "settings.json").read_text(encoding="utf-8") == '{"model": "x"}'

    def test_what_is_staged_seeds_a_slot_home_with_its_symlinks_intact_and_no_login(self, tmp_path: Path) -> None:
        templates, slot_home = tmp_path / "templates", tmp_path / "slot-home"
        slot_home.mkdir()
        stage_templates(_a_whole_home(tmp_path), templates)

        seed_home(templates, slot_home)

        assert (slot_home / ".claude" / "settings.json").read_text(encoding="utf-8") == '{"model": "x"}'
        assert (slot_home / ".claude" / "skills" / "ac-python").readlink() == Path("../../.agents/skills/ac-python")
        assert not (slot_home / ".claude" / ".credentials.json").exists()


class TestTheHomeCommand:
    @staticmethod
    def _run(environment: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "teatree.agent_sandbox.home", *args],
            env={**os.environ, **environment},
            check=False,
            capture_output=True,
            text=True,
        )

    def test_stage_copies_the_seeds_of_the_home_it_runs_in_and_seed_copies_them_out(self, tmp_path: Path) -> None:
        templates, slot_home = tmp_path / "templates", tmp_path / "slot-home"
        slot_home.mkdir()
        environment = {"HOME": str(_a_whole_home(tmp_path))}

        staged = self._run(environment, "stage", str(templates))
        seeded = self._run(environment, "seed", str(templates), str(slot_home))

        assert staged.returncode == seeded.returncode == 0, staged.stderr + seeded.stderr
        assert (slot_home / ".claude" / "settings.json").exists()

    def test_stage_with_no_directory_named_fills_the_templates_directory_the_run_pods_seed_from(
        self, tmp_path: Path
    ) -> None:
        templates = tmp_path / "templates"
        environment = {"HOME": str(_a_whole_home(tmp_path)), TEMPLATES_SETTING: str(templates)}

        staged = self._run(environment, "stage")

        assert staged.returncode == 0, staged.stderr
        assert (templates / "claude" / "settings.json").exists()

    def test_anything_else_says_how_it_is_used(self) -> None:
        answer = self._run({}, "unknown")

        assert answer.returncode == 64
        assert "usage" in answer.stderr


MY_ACCOUNT = pwd.getpwuid(os.getuid()).pw_name


class TestSlotBoot:
    @staticmethod
    def _boot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, account: str = MY_ACCOUNT) -> tuple[Path, Path]:
        home, slot_dir = tmp_path / "slot-home", tmp_path / "slot"
        home.mkdir()
        slot_dir.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv(TEMPLATES_SETTING, str(_templates(tmp_path)))
        monkeypatch.setenv(runner.RUNNER_DIR_SETTING, str(slot_dir))
        monkeypatch.setenv(runner.CHILD_USER_SETTING, account)
        mountinfo = tmp_path / "no-mounts"
        mountinfo.write_text("", encoding="utf-8")
        monkeypatch.setattr(run_boot, "MOUNTINFO", mountinfo)
        # A zero core limit cannot be raised again by this test process.
        monkeypatch.setattr(run_boot, "forbid_core_files", lambda: None)
        return home, slot_dir

    def test_the_run_pod_forbids_core_files_before_it_starts_any_process(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._boot(tmp_path, monkeypatch)
        monkeypatch.setattr(run_boot.os, "chown", lambda *_: None)
        started: list[str] = []
        monkeypatch.setattr(run_boot, "forbid_core_files", lambda: started.append("no core files"))
        monkeypatch.setattr(run_boot, "_seed_as_the_child", lambda *_: started.append("seeding"))
        monkeypatch.setattr(run_boot, "_start_table_publisher", lambda _identity: started.append("publisher"))
        monkeypatch.setattr(runner, "main", lambda *, run_temp_roots=(): started.append("runner") or 0)

        assert run_boot.main() == 0
        assert started == ["no core files", "seeding", "publisher", "runner"]

    def test_only_the_run_boot_arms_the_removal_of_the_runs_temp_files(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._boot(tmp_path, monkeypatch)
        monkeypatch.setattr(run_boot.os, "chown", lambda *_: None)
        armed: list[tuple[Path, ...]] = []
        monkeypatch.setattr(runner, "main", lambda *, run_temp_roots=(): armed.append(run_temp_roots) or 0)

        assert run_boot.main() == 0
        assert armed == [runner.RUN_TEMP_ROOTS]
        assert runner.config_from_env(os.environ).run_temp_roots == ()

    def test_the_pods_process_table_is_published_before_the_runner_serves_and_stops_with_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._boot(tmp_path, monkeypatch)
        monkeypatch.setattr(run_boot.os, "chown", lambda *_: None)
        served: list[PeerReading] = []

        def serve(**_: object) -> int:
            served.append(read_fresh((own_pod_name(),), wait_seconds=30))
            return 0

        monkeypatch.setattr(runner, "main", serve)

        assert run_boot.main() == 0
        ((answered,),) = [reading.tables for reading in served]
        assert answered.usable
        assert read_fresh((own_pod_name(),), wait_seconds=0.5).refusals, "the publisher ended with the run"

    def test_the_table_publisher_is_started_as_the_child_so_it_reads_the_runs_proc_entries(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._boot(tmp_path, monkeypatch)
        monkeypatch.setattr(run_boot.os, "chown", lambda *_: None)
        monkeypatch.setattr(runner, "main", lambda **_: 0)
        start = subprocess.Popen
        publisher_identities: list[PopenIdentity] = []

        def popen(argv: list[str], **identity: Unpack[PopenIdentity]) -> subprocess.Popen[bytes]:
            if run_boot.TABLE_PUBLISHER_MODULE in argv:
                publisher_identities.append(identity)
            return start(argv, **identity)

        monkeypatch.setattr(run_boot.subprocess, "Popen", popen)

        assert run_boot.main() == 0
        assert publisher_identities == [ChildIdentity.of_user(MY_ACCOUNT).popen_arguments()]

    def test_it_gives_the_runner_the_socket_directory_and_the_child_its_home_then_serves(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home, slot_dir = self._boot(tmp_path, monkeypatch)
        owners: list[tuple[Path, int, int]] = []
        monkeypatch.setattr(run_boot.os, "chown", lambda path, uid, gid: owners.append((Path(path), uid, gid)))
        monkeypatch.setattr(runner, "main", lambda **_: 0)

        assert run_boot.main() == 0
        assert owners == [(slot_dir, 0, 0), (home, os.getuid(), os.getgid())]
        assert slot_dir.stat().st_mode & 0o777 == 0o755
        assert (home / ".claude" / "settings.json").exists()

    def test_the_runner_can_search_the_home_at_the_moment_it_hands_it_to_the_child(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home, _slot_dir = self._boot(tmp_path, monkeypatch)
        home.chmod(0o750)
        mountinfo = tmp_path / "mountinfo"
        mountinfo.write_text(f"31 30 0:25 / {home} rw - tmpfs tmpfs rw\n", encoding="utf-8")
        modes_at_each_change_of_owner: list[int] = []

        # The hand-over is the last change of owner; the child is root itself where the tests run as root.
        def note_the_mode_of_the_home(path: Path, _uid: int, _gid: int) -> None:
            if Path(path) == home:
                modes_at_each_change_of_owner.append(home.stat().st_mode & 0o777)

        monkeypatch.setattr(run_boot, "MOUNTINFO", mountinfo)
        monkeypatch.setattr(run_boot.os, "chown", note_the_mode_of_the_home)
        monkeypatch.setattr(runner, "main", lambda **_: 0)

        assert run_boot.main() == 0
        assert modes_at_each_change_of_owner[-1] == 0o755
        assert home.stat().st_mode & 0o777 == 0o755

    @staticmethod
    def _a_kernel_that_lets_only_the_owner_change_a_mode(
        monkeypatch: pytest.MonkeyPatch, owners: dict[Path, int], refused: frozenset[Path] = frozenset()
    ) -> None:
        change_the_mode = Path.chmod

        def chmod(path: Path, mode: int) -> None:
            if path in refused or owners.get(path, run_boot.ROOT) != run_boot.ROOT:
                raise PermissionError(errno.EPERM, "Operation not permitted", str(path))
            change_the_mode(path, mode)

        monkeypatch.setattr(Path, "chmod", chmod)
        monkeypatch.setattr(run_boot.os, "chown", lambda path, uid, _gid: owners.__setitem__(Path(path), uid))
        monkeypatch.setattr(runner, "main", lambda **_: 0)

    def test_a_second_boot_sets_the_mode_of_a_home_the_child_already_owns(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home, _slot_dir = self._boot(tmp_path, monkeypatch)
        home.chmod(0o700)
        owners = {home: os.getuid() + 1}
        self._a_kernel_that_lets_only_the_owner_change_a_mode(monkeypatch, owners)

        assert run_boot.main() == 0
        assert home.stat().st_mode & 0o777 == 0o755
        assert owners[home] == os.getuid()

    def test_a_refused_mode_change_of_the_home_is_a_warning_and_the_child_still_gets_its_home(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        home, _slot_dir = self._boot(tmp_path, monkeypatch)
        home.chmod(0o750)
        owners = {home: os.getuid() + 1}
        self._a_kernel_that_lets_only_the_owner_change_a_mode(monkeypatch, owners, refused=frozenset({home}))

        assert run_boot.main() == 0
        warning = capsys.readouterr().err
        assert str(home) in warning
        assert "0o755" in warning
        assert owners[home] == os.getuid()
        assert (home / ".claude" / "settings.json").exists()

    def test_a_refused_mode_change_of_the_socket_directory_stops_the_boot(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home, slot_dir = self._boot(tmp_path, monkeypatch)
        slot_dir.chmod(0o777)
        self._a_kernel_that_lets_only_the_owner_change_a_mode(monkeypatch, {}, refused=frozenset({slot_dir}))

        with pytest.raises(PermissionError):
            run_boot.main()

        assert not (home / ".claude").exists()

    def test_every_mode_and_owner_change_of_the_boot_goes_through_one_function(self) -> None:
        changers = {"chmod", "fchmod", "lchmod", "chown", "fchown"}
        tree = ast.parse(Path(run_boot.__file__).read_text(encoding="utf-8"))
        homes = {
            function.name
            for function in ast.walk(tree)
            if isinstance(function, ast.FunctionDef)
            for node in ast.walk(function)
            if isinstance(node, ast.Attribute) and node.attr in changers
        }

        assert homes == {"_own_with_mode"}

    def test_the_boot_hands_the_child_the_directories_of_each_volume_mounted_in_its_home_before_it_seeds(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home, _slot_dir = self._boot(tmp_path, monkeypatch)
        mountinfo = tmp_path / "mountinfo"
        mountinfo.write_text(
            f"31 30 0:25 / {home} rw - tmpfs tmpfs rw\n40 31 8:1 /v/cache {home}/.cache/pip rw - ext4 /dev/sda1 rw\n",
            encoding="utf-8",
        )
        handed: list[tuple[Path, int, int]] = []
        monkeypatch.setattr(run_boot, "MOUNTINFO", mountinfo)
        monkeypatch.setattr(run_boot.os, "chown", lambda *_args: None)
        monkeypatch.setattr(run_boot.os, "lchown", lambda path, uid, gid: handed.append((Path(path), uid, gid)))
        monkeypatch.setattr(runner, "main", lambda **_: 0)

        assert run_boot.main() == 0
        assert handed == [
            (home / ".cache", os.getuid(), os.getgid()),
            (home / ".cache" / "pip", os.getuid(), os.getgid()),
        ]

    @pytest.mark.skipif(os.geteuid() == 0, reason="root can switch to any account, so nothing would refuse the seeding")
    def test_the_home_is_never_seeded_by_the_runner_itself_when_the_switch_to_the_child_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home, _slot_dir = self._boot(tmp_path, monkeypatch, account="root")
        monkeypatch.setattr(run_boot.os, "chown", lambda *_args: None)
        monkeypatch.setattr(runner, "main", lambda **_: 0)

        with pytest.raises(PermissionError):
            run_boot.main()

        assert not (home / ".claude").exists()

    def test_a_missing_child_account_stops_the_boot_before_it_changes_anything(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _home, slot_dir = self._boot(tmp_path, monkeypatch, account="no-such-agent-user")
        mode_before = slot_dir.stat().st_mode

        assert run_boot.main() == runner.EX_CONFIG
        assert "no-such-agent-user" in capsys.readouterr().err
        assert slot_dir.stat().st_mode == mode_before


SLOT_MOUNTINFO = "\n".join(
    [
        "31 30 0:25 / /home/factory rw - tmpfs tmpfs rw,size=262144k",
        "40 31 8:1 /v/projects /home/factory/.claude/projects rw - ext4 /dev/sda1 rw",
        "41 31 8:1 /v/cache /home/factory/.cache rw - ext4 /dev/sda1 rw",
        "42 31 8:1 /v/space /home/factory/my\\040dir/sub rw - ext4 /dev/sda1 rw",
        "45 31 8:1 /v/skills /home/factory/.agents/skills ro - ext4 /dev/sda1 rw",
        "46 45 8:1 /v/deep /home/factory/.agents/skills/inner/deep rw - ext4 /dev/sda1 rw",
        "43 30 8:1 /v/bridge /run/factory-agent-bridge ro - ext4 /dev/sda1 rw",
        "44 30 8:1 /v/other /home/operator/else rw - ext4 /dev/sda1 rw",
    ]
)
HOME_IN_THE_SLOT = Path("/home/factory")


class TestTheMountPointsAboveAVolumeInTheHome:
    def test_only_the_mounts_below_the_home_are_found_with_their_escapes_read_and_their_access_noted(self) -> None:
        assert run_boot.mounts_below(HOME_IN_THE_SLOT, SLOT_MOUNTINFO) == [
            run_boot.Mount(Path("/home/factory/.agents/skills"), read_only=True),
            run_boot.Mount(Path("/home/factory/.agents/skills/inner/deep"), read_only=False),
            run_boot.Mount(Path("/home/factory/.cache"), read_only=False),
            run_boot.Mount(Path("/home/factory/.claude/projects"), read_only=False),
            run_boot.Mount(Path("/home/factory/my dir/sub"), read_only=False),
        ]

    def test_every_writable_directory_from_the_home_down_to_each_mount_is_handed_to_the_child_once_parents_first(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        handed: list[tuple[Path, int, int]] = []
        monkeypatch.setattr(run_boot.os, "lchown", lambda path, uid, gid: handed.append((Path(path), uid, gid)))

        run_boot._hand_the_child_its_mount_points(HOME_IN_THE_SLOT, ChildIdentity(7, 8), SLOT_MOUNTINFO)

        assert handed == [
            (HOME_IN_THE_SLOT / ".agents", 7, 8),
            (HOME_IN_THE_SLOT / ".agents" / "skills" / "inner" / "deep", 7, 8),
            (HOME_IN_THE_SLOT / ".cache", 7, 8),
            (HOME_IN_THE_SLOT / ".claude", 7, 8),
            (HOME_IN_THE_SLOT / ".claude" / "projects", 7, 8),
            (HOME_IN_THE_SLOT / "my dir", 7, 8),
            (HOME_IN_THE_SLOT / "my dir" / "sub", 7, 8),
        ]

    def test_a_home_with_no_mount_below_it_hands_over_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        handed: list[Path] = []
        monkeypatch.setattr(run_boot.os, "lchown", lambda path, _uid, _gid: handed.append(Path(path)))

        run_boot._hand_the_child_its_mount_points(
            HOME_IN_THE_SLOT, ChildIdentity(7, 8), "31 30 0:25 / /home/factory rw - tmpfs tmpfs rw\n"
        )

        assert handed == []
