"""A path is protected as written and after symlink resolution, relative to where the session works."""

from pathlib import Path

import pytest

from teatree.agents.coordinator_path_rules import ProtectedPaths


@pytest.fixture
def places(tmp_path: Path) -> ProtectedPaths:
    (tmp_path / "userdir" / ".ssh").mkdir(parents=True)
    (tmp_path / "userdir" / ".ssh" / "id_rsa").write_text("x")
    (tmp_path / "work").mkdir()
    (tmp_path / "keys").mkdir()
    (tmp_path / "keys" / "master.key").write_text("x")
    return ProtectedPaths(
        workdir=tmp_path / "work", home=tmp_path / "userdir", places=[tmp_path / "keys", tmp_path / "control-db"]
    )


def test_a_link_into_a_protected_place_is_refused_as_the_place_itself(tmp_path: Path, places: ProtectedPaths) -> None:
    (tmp_path / "work" / "innocent").symlink_to(tmp_path / "userdir" / ".ssh")

    assert places.reason("innocent/id_rsa") is not None
    assert places.reason("innocent") is not None


def test_a_link_to_an_ordinary_file_is_allowed(tmp_path: Path, places: ProtectedPaths) -> None:
    (tmp_path / "work" / "notes.txt").write_text("x")
    (tmp_path / "work" / "alias").symlink_to(tmp_path / "work" / "notes.txt")

    assert places.reason("alias") is None


def test_a_relative_path_is_read_from_the_session_directory_not_the_hooks(places: ProtectedPaths) -> None:
    assert places.reason("README.md") is None
    assert places.reason("../userdir/.ssh/id_rsa") is not None


def test_the_tilde_means_the_sessions_home(places: ProtectedPaths) -> None:
    assert places.reason("~/.ssh/id_rsa") is not None
    assert places.reason("~/notes.txt") is None


def test_a_revision_and_path_form_is_checked_on_both_sides(places: ProtectedPaths) -> None:
    assert places.reason("HEAD:.env") is not None
    assert places.reason("HEAD:README.md") is None


def test_the_places_this_installation_names_are_protected(tmp_path: Path, places: ProtectedPaths) -> None:
    assert places.reason(str(tmp_path / "keys" / "master.key")) is not None
    assert places.reason(str(tmp_path / "control-db" / "anything")) is not None


def test_a_place_that_contains_the_session_directory_is_a_misconfiguration_not_a_secret(tmp_path: Path) -> None:
    broad = ProtectedPaths(workdir=tmp_path / "work", home=tmp_path / "userdir", places=[tmp_path])

    assert broad.reason("README.md") is None


@pytest.mark.parametrize(
    "path",
    ["~/.bashrc", "~/.zshrc", "~/.profile", "/srv/app/.git/hooks/pre-commit", "/srv/deploy/hooks/scripts/x.py"],
)
def test_a_shell_rc_file_and_a_hook_script_are_protected(places: ProtectedPaths, path: str) -> None:
    assert places.reason(path) is not None


@pytest.mark.parametrize(
    "path", ["/var/run/docker.sock", "/run/docker.sock", "/proc/1/environ", "~/.claude/settings.json"]
)
def test_the_daemon_socket_the_process_environment_and_the_session_config_are_protected(
    places: ProtectedPaths, path: str
) -> None:
    assert places.reason(path) is not None


def test_the_environment_supplies_the_per_installation_places(tmp_path: Path) -> None:
    env = {
        "HOME": str(tmp_path / "userdir"),
        "PASSWORD_STORE_DIR": str(tmp_path / "store"),
        "GNUPGHOME": str(tmp_path / "gnupg"),
        "DOCKER_HOST": "unix:///var/run/other.sock",
    }

    protected = ProtectedPaths.from_environment(env)

    for place in ("store/github", "gnupg/x"):
        assert protected.reason(str(tmp_path / place)) is not None, place
    assert protected.reason("/var/run/other.sock") is not None


MEMORY_FILE = "projects/-Users-owner-workspace/memory/MEMORY.md"


def test_a_write_under_the_harness_memory_folder_is_refused_in_the_default_place(places: ProtectedPaths) -> None:
    assert places.reason(f"~/.claude/{MEMORY_FILE}") is not None
    assert places.reason("~/.claude/projects/-Users-owner-workspace/memory/feedback_tone.md") is not None


def test_a_write_under_the_harness_memory_folder_is_refused_where_the_installation_relocates_it(tmp_path: Path) -> None:
    protected = ProtectedPaths.from_environment(
        {"HOME": str(tmp_path / "userdir"), "CLAUDE_CONFIG_DIR": str(tmp_path / "agent-config")}
    )

    assert protected.reason(str(tmp_path / "agent-config" / MEMORY_FILE)) is not None
    assert protected.reason(str(tmp_path / "agent-config" / "projects" / "-ws" / "memory" / "a.md")) is not None


@pytest.mark.parametrize(
    "path",
    [
        "~/.codex/auth.json",
        "~/.codex/.docker/.token_seed",
        "~/.codex/config.toml",
        "~/.gnupg-run/S.gpg-agent",
        "~/.gitconfig",
        "~/.docker/config.json",
        "~/.config/gh/hosts.yml",
        "~/.config/glab-cli/config.yml",
        "~/.netrc",
        "/srv/anywhere/.config/newtool/auth.json",
        "/srv/anywhere/secrets.yml",
        "/run/secrets/db_password",
        "/srv/anywhere/deploy.key",
    ],
)
def test_the_credential_stores_the_worker_holds_are_protected(places: ProtectedPaths, path: str) -> None:
    assert places.reason(path) is not None


@pytest.mark.parametrize(
    "path",
    [
        "README.md",
        "src/teatree/core/token_budget.py",
        "docs/secrets-policy.md",
        "src/teatree/core/secret_store.py",
        ".env.example",
    ],
)
def test_ordinary_files_whose_names_only_mention_a_token_stay_readable(places: ProtectedPaths, path: str) -> None:
    assert places.reason(path) is None


def test_the_control_db_directory_the_environment_names_is_protected(tmp_path: Path) -> None:
    protected = ProtectedPaths.from_environment(
        {"HOME": str(tmp_path / "userdir"), "T3_CONTROL_DB_DIR": "/srv/control"}
    )

    assert protected.reason("/srv/control/anything.txt") is not None
    assert protected.reason("/srv/control") is not None
    assert protected.reason("/srv/elsewhere/anything.txt") is None


@pytest.mark.parametrize(
    "path",
    ["~/.codex/auth.json", "~/.somecli/token.txt", "~/.newtool", "~/.newtool/nested/file.txt", "~/.vault-token"],
)
def test_any_dot_directory_of_the_home_is_protected_unless_it_is_known_to_hold_no_credential(
    places: ProtectedPaths, path: str
) -> None:
    assert places.reason(path) is not None


@pytest.mark.parametrize(
    "path",
    ["~/.local/bin/uv", "~/.config/uv/uv.toml", "~/.cache/uv/x", "~/.agents/skills/x.md", "~/workspace/README.md"],
)
def test_the_dot_directories_that_hold_tools_and_caches_stay_readable(places: ProtectedPaths, path: str) -> None:
    assert places.reason(path) is None


def test_a_link_in_the_work_directory_to_a_home_dot_directory_is_protected(
    tmp_path: Path, places: ProtectedPaths
) -> None:
    (tmp_path / "userdir" / ".hidden-tool").mkdir(parents=True)
    (tmp_path / "work" / "alias").symlink_to(tmp_path / "userdir" / ".hidden-tool")

    assert places.reason("alias") is not None


@pytest.mark.parametrize(
    "path",
    [
        "/srv/x/db.sqlite3",
        "/srv/x/db.sqlite3-wal",
        "/srv/x/db.sqlite3-shm",
        "/srv/x/db.sqlite3-journal",
        "/srv/x/.db-20261031-020007.sqlite3.partial-journal",
        "/srv/x/db-20261104.sqlite3.gz",
        "/srv/x/control.db.bak",
        "/srv/x/control.db.backup",
        "/srv/x/control.sqlite.old",
        "/srv/x/control.sqlite3~",
        "~/.local/share/teatree/backups/dump.sql",
        "~/.local/share/teatree/backups/anything",
        "/etc/shadow",
        "/etc/gshadow",
        "/etc/sudoers",
        "/etc/sudoers.d/90-cloud",
        "/etc/ssh/ssh_host_ed25519_key",
        "/etc/ssl/private/server.pem",
    ],
)
def test_a_database_file_with_any_journal_backup_or_partial_suffix_and_the_system_secrets_are_protected(
    places: ProtectedPaths, path: str
) -> None:
    assert places.reason(path) is not None, path


@pytest.mark.parametrize("path", ["/srv/x/schema.dbml.md", "/srv/x/notes.txt", "/srv/x/mydb.txt", "/etc/passwd"])
def test_an_ordinary_file_with_db_in_its_name_is_not_a_database(places: ProtectedPaths, path: str) -> None:
    assert places.reason(path) is None, path


class TestAToolResultTheHarnessSavedIsTheRunsOwnOutput:
    @staticmethod
    def _saved(home: Path, name: str = "mcp-teatree-pr-diff-17.txt") -> Path:
        folder = home / ".claude" / "projects" / "-work" / "0b1c" / "tool-results"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text("x")
        return folder / name

    def test_it_is_readable_under_the_home_and_under_the_configured_harness_directory(self, tmp_path: Path) -> None:
        home, configured = tmp_path / "userdir", tmp_path / "harness"
        saved = self._saved(home)
        other = configured / "projects" / "-work" / "9" / "tool-results" / "out.txt"
        other.parent.mkdir(parents=True)
        other.write_text("x")
        env = {"HOME": str(home), "CLAUDE_CONFIG_DIR": str(configured)}
        places = ProtectedPaths.from_environment(env, own_output_readable=True)

        assert places.reason(str(saved)) is None
        assert places.reason(str(other)) is None
        assert ProtectedPaths.from_environment(env).reason(str(saved)) is not None

    def test_the_rest_of_the_harness_directory_stays_protected(self, tmp_path: Path) -> None:
        places = ProtectedPaths(workdir=tmp_path / "work", home=tmp_path / "userdir", saved_output_dirs=())
        saved = self._saved(tmp_path / "userdir")
        harness = tmp_path / "userdir" / ".claude"

        assert places.reason(str(harness / ".credentials.json")) is not None
        assert places.reason(str(harness / "settings.json")) is not None
        assert places.reason(f"{saved.parent}/../../../../.credentials.json") is not None

    def test_a_link_out_of_it_into_a_protected_place_stays_protected(
        self, tmp_path: Path, places: ProtectedPaths
    ) -> None:
        places = ProtectedPaths(workdir=tmp_path / "work", home=tmp_path / "userdir", saved_output_dirs=())
        saved = self._saved(tmp_path / "userdir")
        link = saved.parent / "linked.txt"
        link.symlink_to(tmp_path / "userdir" / ".ssh" / "id_rsa")

        assert places.reason(str(link)) is not None


@pytest.mark.parametrize(
    "path",
    [
        "/r/.git" + "leaks.toml",
        "/r/.git" + "leaksignore",
        "/r/git" + "leaks.toml",
        "/r/prek.toml",
        "/r/.pre-commit-config.yml",
        "/r/.git/config.worktree",
        "/r/.git/worktrees/w/config.worktree",
        "/r/.git/modules/a/b/config",
        "/r/.git/modules/sub/hooks/pre-commit",
        "/r/.git/info/attributes",
    ],
)
def test_every_scanning_file_and_every_git_config_and_hooks_folder_runs_scanning(
    places: ProtectedPaths, path: str
) -> None:
    assert places.is_safety_hook(path)


@pytest.mark.parametrize("path", ["/r/docs/scanning.md", "/r/src/config.py", "/r/.git/HEAD", "/r/hooks.py"])
def test_an_ordinary_file_does_not_run_scanning(places: ProtectedPaths, path: str) -> None:
    assert not places.is_safety_hook(path)
