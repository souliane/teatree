"""Tests for ``teatree.paths`` helpers."""

import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from teatree import paths
from teatree.config.control_database import URL_SETTING
from teatree.paths import (
    GENERATION_MARKER,
    PRIMARY_CLONE_SENTINEL,
    CanonicalDBFromWorktreeError,
    ResolvedDataDir,
    UnverifiedCanonicalDbAccessError,
    _worktree_isolation_root,
    data_dir_root,
    resolve_data_dir,
    running_from_worktree,
)
from tests._git_repo import make_git_repo, run_git


def _make_repo(root: Path, *, worktree: bool) -> Path:
    if not worktree:
        return make_git_repo(root)
    root.mkdir(parents=True, exist_ok=True)
    (root / ".git").write_text("gitdir: /somewhere/.git/worktrees/x\n", encoding="utf-8")
    return root


class TestRunningFromWorktree:
    def test_git_file_is_worktree(self, tmp_path: Path) -> None:
        repo = _make_repo(tmp_path / "wt", worktree=True)
        assert running_from_worktree(repo) is True

    def test_git_dir_is_primary_clone(self, tmp_path: Path) -> None:
        repo = _make_repo(tmp_path / "main", worktree=False)
        assert running_from_worktree(repo) is False

    def test_no_git_is_not_worktree(self, tmp_path: Path) -> None:
        (tmp_path / "bare").mkdir()
        assert running_from_worktree(tmp_path / "bare") is False

    def test_vendored_core_inside_a_fork_worktree_is_a_worktree(self, tmp_path: Path) -> None:
        # A vendoring fork's core tree has no .git of its own — the fork
        # checkout that CONTAINS it decides. Read as "not a worktree", the
        # vendored code of a fork WORKTREE resolved onto the true canonical DB.
        fork = _make_repo(tmp_path / "fork-wt", worktree=True)
        vendored = fork / "vendor" / "teatree"
        vendored.mkdir(parents=True)
        assert running_from_worktree(vendored) is True

    def test_vendored_core_inside_a_fork_primary_clone_is_primary(self, tmp_path: Path) -> None:
        fork = _make_repo(tmp_path / "fork", worktree=False)
        vendored = fork / "vendor" / "teatree"
        vendored.mkdir(parents=True)
        assert running_from_worktree(vendored) is False

    def test_no_git_anywhere_is_refused_not_treated_as_primary(self, tmp_path: Path) -> None:
        """A scratch extract with no .git must never be read as the primary clone.

        A ``git archive | tar -x`` extract (or any bare copy) has no ``.git`` at
        all, which previously resolved identically to the genuine primary clone
        case and silently pointed at the real canonical control DB.
        """
        bare = tmp_path / "scratch-extract"
        bare.mkdir()
        with pytest.raises(UnverifiedCanonicalDbAccessError, match=str(bare)):
            resolve_data_dir(env={}, home=tmp_path / "home", repo_root=bare)

    def test_primary_clone_sentinel_is_still_trusted(self) -> None:
        """The synthetic cold-reader marker has no .git either, but must stay trusted."""
        resolved = resolve_data_dir(env={}, home=Path("/nonexistent-home"), repo_root=PRIMARY_CLONE_SENTINEL)
        assert resolved.auto_isolated is False


SEALED_GENERATION = "a" * 40
GENERATION_ENV = {"FACTORY_GENERATION": SEALED_GENERATION}


def _sealed_tree(root: Path, *, stamped: str = SEALED_GENERATION) -> Path:
    root.mkdir(parents=True)
    (root / GENERATION_MARKER).write_text(f"{stamped}\n", encoding="utf-8")
    return root


class TestUnverifiedRootGuard:
    """A root with no verifiable primary clone is refused; a sealed generation tree and a sandbox are not."""

    def test_sealed_generation_tree_running_as_its_generation_resolves_the_primary_data_dir(
        self, tmp_path: Path
    ) -> None:
        tree = _sealed_tree(tmp_path / "generation")
        resolved = resolve_data_dir(env=dict(GENERATION_ENV), home=tmp_path / "home", repo_root=tree)
        assert resolved == ResolvedDataDir(tmp_path / "home" / ".local" / "share" / "teatree", auto_isolated=False)

    def test_vendored_core_inside_a_sealed_generation_tree_is_accepted(self, tmp_path: Path) -> None:
        core = _sealed_tree(tmp_path / "generation") / "vendor" / "teatree"
        core.mkdir(parents=True)
        resolved = resolve_data_dir(env=dict(GENERATION_ENV), home=tmp_path / "home", repo_root=core)
        assert resolved.auto_isolated is False

    @pytest.mark.parametrize(
        "env",
        [{}, {"FACTORY_GENERATION": "b" * 40}],
        ids=["process-runs-no-generation", "process-runs-another-generation"],
    )
    def test_sealed_tree_is_refused_unless_the_process_runs_that_generation(
        self, tmp_path: Path, env: dict[str, str]
    ) -> None:
        tree = _sealed_tree(tmp_path / "copied-scratch")
        with pytest.raises(UnverifiedCanonicalDbAccessError):
            resolve_data_dir(env=env, home=tmp_path / "home", repo_root=tree)

    def test_marker_that_is_not_a_full_sha_is_refused(self, tmp_path: Path) -> None:
        tree = _sealed_tree(tmp_path / "generation", stamped="not-a-sha")
        with pytest.raises(UnverifiedCanonicalDbAccessError):
            resolve_data_dir(env={"FACTORY_GENERATION": "not-a-sha"}, home=tmp_path / "home", repo_root=tree)

    def test_empty_dot_git_directory_is_refused(self, tmp_path: Path) -> None:
        scratch = tmp_path / "scratch"
        (scratch / ".git").mkdir(parents=True)
        with pytest.raises(UnverifiedCanonicalDbAccessError):
            resolve_data_dir(env={}, home=tmp_path / "home", repo_root=scratch)

    def test_git_init_scratch_with_no_commit_is_refused(self, tmp_path: Path) -> None:
        scratch = make_git_repo(tmp_path / "scratch", initial_commit=False)
        with pytest.raises(UnverifiedCanonicalDbAccessError):
            resolve_data_dir(env={}, home=tmp_path / "home", repo_root=scratch)

    def test_a_registered_git_repository_with_a_commit_is_accepted(self, tmp_path: Path) -> None:
        clone = make_git_repo(tmp_path / "clone")
        resolved = resolve_data_dir(env={"FACTORY_CLONE_DIR": str(clone)}, home=tmp_path / "home", repo_root=clone)
        assert resolved == ResolvedDataDir(tmp_path / "home" / ".local" / "share" / "teatree", auto_isolated=False)

    def test_a_registered_repository_whose_head_lives_in_packed_refs_is_accepted(self, tmp_path: Path) -> None:
        clone = make_git_repo(tmp_path / "clone")
        run_git(clone, "pack-refs", "--all")
        assert not list((clone / ".git" / "refs" / "heads").iterdir())
        assert (
            resolve_data_dir(
                env={"FACTORY_CLONE_DIR": str(clone)}, home=tmp_path / "home", repo_root=clone
            ).auto_isolated
            is False
        )

    def test_a_registered_repository_with_a_detached_head_is_accepted(self, tmp_path: Path) -> None:
        clone = make_git_repo(tmp_path / "clone")
        run_git(clone, "checkout", "-q", "--detach")
        assert (
            resolve_data_dir(
                env={"FACTORY_CLONE_DIR": str(clone)}, home=tmp_path / "home", repo_root=clone
            ).auto_isolated
            is False
        )

    def test_explicit_sandbox_data_dir_is_accepted_for_an_unverified_tree(self, tmp_path: Path) -> None:
        bare = tmp_path / "scratch-extract"
        bare.mkdir()
        sandbox = tmp_path / "sandbox"
        resolved = resolve_data_dir(env={"XDG_DATA_HOME": str(sandbox)}, home=tmp_path / "home", repo_root=bare)
        assert resolved == ResolvedDataDir(sandbox / "teatree", auto_isolated=False)

    def test_explicit_data_home_naming_the_canonical_dir_is_still_refused(self, tmp_path: Path) -> None:
        bare = tmp_path / "scratch-extract"
        bare.mkdir()
        canonical_home = tmp_path / "home" / ".local" / "share"
        with pytest.raises(UnverifiedCanonicalDbAccessError):
            resolve_data_dir(env={"XDG_DATA_HOME": str(canonical_home)}, home=tmp_path / "home", repo_root=bare)

    def test_t3_help_runs_from_a_sealed_generation_archive_tree(self, tmp_path: Path) -> None:
        repo = Path(__file__).resolve().parents[1]
        archive = _sealed_tree(tmp_path / "archive")
        shutil.copytree(
            repo / "src" / "teatree", archive / "src" / "teatree", ignore=shutil.ignore_patterns("__pycache__")
        )
        shutil.copy2(repo / "pyproject.toml", archive / "pyproject.toml")
        (archive / "skills").mkdir()
        env = {
            **os.environ,
            "HOME": str(tmp_path / "home"),
            "PYTHONPATH": str(archive / "src"),
            "FACTORY_GENERATION": SEALED_GENERATION,
        }
        for name in ("XDG_DATA_HOME", URL_SETTING, "T3_DATA_DIR", "FACTORY_SRC_DIR"):
            env.pop(name, None)
        entry = "import sys; sys.argv[0] = 't3'; from t3_bootstrap import main; main()"
        result = subprocess.run(
            [sys.executable, "-c", entry, "--help"], env=env, text=True, capture_output=True, check=False
        )
        assert result.returncode == 0, result.stderr
        assert "Usage: t3" in result.stdout


class TestLazyModuleAttributes:
    """Importing this module from a `.git`-less sandbox must not itself raise.

    The pre-push leak gate copies its trusted source manifest into a bare temp
    tree (deliberately no `.git`, to isolate the scan from any uncommitted
    influence) and runs Python there with no DB-touching intent at all. That
    sandbox importing `teatree.paths` (directly, or via anything that merely
    names a class from it) must succeed; only an actual access to
    `DATA_DIR` is the real point of risk and must still refuse.
    """

    def _copy_leaf_module(self, dest_src: Path) -> None:
        real_src = Path(__file__).resolve().parents[1] / "src"
        pkg = dest_src / "teatree"
        pkg.mkdir(parents=True)
        (pkg / "__init__.py").touch()
        for name in ("paths.py", "generation.py", "git_sha.py", "mount_identity.py"):
            shutil.copy2(real_src / "teatree" / name, pkg / name)

    def test_bare_sandbox_import_does_not_raise(self, tmp_path: Path) -> None:
        sandbox_src = tmp_path / "sandbox" / "src"
        self._copy_leaf_module(sandbox_src)
        assert not (sandbox_src.parent / ".git").exists()
        script = "import teatree.paths; print('import-ok')"
        env = dict(os.environ, PYTHONPATH=str(sandbox_src), HOME=str(tmp_path / "home"))
        result = subprocess.run(
            [sys.executable, "-P", "-S", "-c", script], env=env, text=True, capture_output=True, check=False
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "import-ok"

    def test_bare_sandbox_still_refuses_an_actual_db_access(self, tmp_path: Path) -> None:
        sandbox_src = tmp_path / "sandbox" / "src"
        self._copy_leaf_module(sandbox_src)
        script = "import teatree.paths as p; p.DATA_DIR"
        env = dict(os.environ, PYTHONPATH=str(sandbox_src), HOME=str(tmp_path / "home"))
        result = subprocess.run(
            [sys.executable, "-P", "-S", "-c", script], env=env, text=True, capture_output=True, check=False
        )
        assert result.returncode != 0
        assert "UnverifiedCanonicalDbAccessError" in result.stderr


class TestDataDirRootHonoursMonkeypatchTeardown:
    """Round 3: a live patch must steer ``data_dir_root()``, and its teardown must not pin a stale value.

    ``DATA_DIR`` is a PEP 562 lazy module attribute whose ``__getattr__`` never
    raises, so ``monkeypatch.setattr("teatree.paths.DATA_DIR", ...)``'s ``undo()``
    reads the resolved value back as "the old value to restore" and re-pins it in
    ``teatree.paths.__dict__`` forever, instead of deleting the key and restoring
    the lazy path. A later, higher-scoped fixture in the SAME pytest worker then
    silently reads the previous test's isolated (and by then torn-down) data dir.
    ``monkeypatch.setitem(vars(teatree.paths), "DATA_DIR", ...)`` is what
    ``tests/conftest.py``'s ``_isolate_env`` fixture actually uses.
    """

    def test_data_dir_root_is_steered_by_a_live_setitem_patch(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setitem(vars(paths), "DATA_DIR", Path("/isolated-test-path"))
        assert data_dir_root() == Path("/isolated-test-path")

    @pytest.mark.timeout(300)
    def test_conftests_isolate_env_fixture_leaves_no_stale_data_dir_pin(self) -> None:
        """Runs two real tests through the actual ``tests/conftest.py`` in a fresh pytest subprocess.

        The first lets ``isolated_test_process_env`` patch and tear down
        ``DATA_DIR`` normally; a second, module-scoped autouse fixture then reads
        ``vars(teatree.paths)`` BEFORE the second test's own function-scoped isolation
        reapplies. A future revert of the real fixture's ``setitem`` call back to
        ``setattr`` makes this see the first test's torn-down isolated dir instead of a
        clean module — reproducing exactly what the round-3 review found live.
        """
        repo_root = Path(__file__).resolve().parents[1]
        scratch = repo_root / "tests" / "_zz_scratch_data_dir_pin_probe"
        scratch.mkdir(exist_ok=True)
        (scratch / "__init__.py").touch()
        (scratch / "test_a_first.py").write_text("def test_one():\n    pass\n", encoding="utf-8")
        (scratch / "test_b_second.py").write_text(
            "import pytest\n"
            "from teatree import paths\n\n\n"
            "@pytest.fixture(scope='module', autouse=True)\n"
            "def _module_scoped_reader():\n"
            "    print('PIN_PROBE:', 'DATA_DIR' in vars(paths))\n"
            "    yield\n\n\n"
            "def test_two():\n"
            "    pass\n",
            encoding="utf-8",
        )
        try:
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    str(scratch / "test_a_first.py"),
                    str(scratch / "test_b_second.py"),
                    "-s",
                    "-n",
                    "0",
                    "--no-migrations",
                    "--reuse-db",
                ],
                cwd=repo_root,
                text=True,
                capture_output=True,
                check=True,
                timeout=240,
            )
        finally:
            shutil.rmtree(scratch)
        assert "PIN_PROBE: False" in result.stdout, result.stdout


class TestResolveDataDir:
    def test_primary_clone_uses_canonical(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        repo = _make_repo(tmp_path / "main", worktree=False)
        resolved = resolve_data_dir(env={"FACTORY_CLONE_DIR": str(repo)}, home=home, repo_root=repo)
        assert resolved == ResolvedDataDir(home / ".local" / "share" / "teatree", auto_isolated=False)

    def test_primary_clone_respects_xdg(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        repo = _make_repo(tmp_path / "main", worktree=False)
        xdg = tmp_path / "xdg"
        resolved = resolve_data_dir(env={"XDG_DATA_HOME": str(xdg)}, home=home, repo_root=repo)
        assert resolved == ResolvedDataDir(xdg / "teatree", auto_isolated=False)

    def test_worktree_auto_isolates_deterministically(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        repo = _make_repo(tmp_path / "wt", worktree=True)
        first = resolve_data_dir(env={}, home=home, repo_root=repo)
        second = resolve_data_dir(env={}, home=home, repo_root=repo)
        assert first == second
        assert first.auto_isolated is True
        assert first.path.parent == _worktree_isolation_root(home)

    def test_auto_isolated_path_is_not_under_canonical_data_dir(self, tmp_path: Path) -> None:
        """H1 regression: isolated DBs must not live under the scanned canonical dir."""
        home = tmp_path / "home"
        repo = _make_repo(tmp_path / "wt", worktree=True)
        resolved = resolve_data_dir(env={}, home=home, repo_root=repo)
        canonical_data_dir = home / ".local" / "share" / "teatree"
        with pytest.raises(ValueError, match=r"subpath|does not start with"):
            resolved.path.resolve().relative_to(canonical_data_dir.resolve())

    def test_worktree_isolation_differs_per_repo(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        a = _make_repo(tmp_path / "wt-a", worktree=True)
        b = _make_repo(tmp_path / "wt-b", worktree=True)
        assert resolve_data_dir(env={}, home=home, repo_root=a) != resolve_data_dir(env={}, home=home, repo_root=b)

    def test_worktree_respects_explicit_sandbox_xdg(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        repo = _make_repo(tmp_path / "wt", worktree=True)
        sandbox = tmp_path / "sbx"
        resolved = resolve_data_dir(env={"XDG_DATA_HOME": str(sandbox)}, home=home, repo_root=repo)
        assert resolved == ResolvedDataDir(sandbox / "teatree", auto_isolated=False)

    def test_worktree_pointing_at_true_canonical_hard_fails(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        repo = _make_repo(tmp_path / "wt", worktree=True)
        canonical_xdg = home / ".local" / "share"
        with pytest.raises(CanonicalDBFromWorktreeError):
            resolve_data_dir(env={"XDG_DATA_HOME": str(canonical_xdg)}, home=home, repo_root=repo)

    def test_vendored_core_in_a_fork_worktree_auto_isolates(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        fork = _make_repo(tmp_path / "fork-wt", worktree=True)
        vendored = fork / "vendor" / "teatree"
        vendored.mkdir(parents=True)

        resolved = resolve_data_dir(env={}, home=home, repo_root=vendored)

        assert resolved.auto_isolated is True
        assert resolved.path.parent == _worktree_isolation_root(home)


class TestIsolatedSlug:
    def test_slug_is_deterministic_and_short(self) -> None:
        slug = paths.isolated_slug(Path("/some/worktree/org/repo"))
        assert slug == paths.isolated_slug(Path("/some/worktree/org/repo"))
        assert len(slug) == 12

    def test_distinct_repos_get_distinct_slugs(self) -> None:
        assert paths.isolated_slug(Path("/a/repo")) != paths.isolated_slug(Path("/b/repo"))

    def test_slug_matches_resolve_data_dir(self, tmp_path: Path) -> None:
        """The reaper's slug must equal the dir name the resolver actually creates."""
        home = tmp_path / "home"
        repo = _make_repo(tmp_path / "wt", worktree=True)
        resolved = resolve_data_dir(env={}, home=home, repo_root=repo)
        assert resolved.path.name == paths.isolated_slug(repo)
        assert resolved.path.parent == _worktree_isolation_root(home)

    def test_auto_isolated_dir_ends_in_teatree_worktrees(self) -> None:
        assert paths.auto_isolated_worktrees_dir().name == "teatree-worktrees"


class TestIsolatedEnvDirOpensStampedAtBirth:
    """An auto-isolated env dir carries its owner from its first byte.

    The stamp is the only venue-independent evidence a reaper has: a scan answers
    "did THIS venue find an owner", which a container answers
    "no" for every host worktree. So the stamp must not be something a later pass
    hopes to backfill — the dir has to be born with it.
    """

    def test_the_stamp_names_the_checkout_that_owns_the_dir(self, tmp_path: Path) -> None:
        data_dir, repo_root = tmp_path / "teatree-worktrees" / "slug", tmp_path / "checkout"

        paths.IsolatedEnvDir(data_dir).open_for(repo_root)

        assert paths.IsolatedEnvDir(data_dir).owner == repo_root


class TestStampRecordsWhereTheOwnerLives:
    """The stamp records where the owner physically lives, so another venue's same-named path is not it."""

    def test_a_stamp_records_the_owners_location_beside_its_path(self, tmp_path: Path) -> None:
        env_dir, owner = tmp_path / "slug", tmp_path / "checkout"
        owner.mkdir()

        paths.IsolatedEnvDir(env_dir).stamp_owner(owner)

        assert paths.IsolatedEnvDir(env_dir).owner_location == paths.physical_location(owner)
        assert paths.IsolatedEnvDir(env_dir).owner_location is not None

    def test_a_legacy_stamp_gains_the_location_of_the_venue_that_next_sees_it(self, tmp_path: Path) -> None:
        env_dir, owner = tmp_path / "slug", tmp_path / "checkout"
        env_dir.mkdir()
        (env_dir / paths.OWNER_STAMP_NAME).write_text(f"{owner}\n", encoding="utf-8")
        assert paths.IsolatedEnvDir(env_dir).owner_location is None, "control: a legacy stamp records none"

        paths.IsolatedEnvDir(env_dir).stamp_owner(owner)

        assert paths.IsolatedEnvDir(env_dir).owner_location == paths.physical_location(owner)

    def test_a_recorded_location_is_never_overwritten_by_another_venue(self, tmp_path: Path) -> None:
        env_dir, owner = tmp_path / "slug", tmp_path / "checkout"
        paths.IsolatedEnvDir(env_dir).stamp_owner(owner)
        (env_dir / paths.OWNER_LOCATION_NAME).write_text("259:2:/as/the/host/saw/it\n", encoding="utf-8")

        paths.IsolatedEnvDir(env_dir).stamp_owner(owner)

        assert paths.IsolatedEnvDir(env_dir).owner_location == "259:2:/as/the/host/saw/it"

    def test_a_new_owner_drops_the_previous_owners_location(self, tmp_path: Path) -> None:
        env_dir = tmp_path / "slug"
        paths.IsolatedEnvDir(env_dir).stamp_owner(tmp_path / "first")
        (env_dir / paths.OWNER_LOCATION_NAME).write_text("259:2:/first\n", encoding="utf-8")

        paths.IsolatedEnvDir(env_dir).stamp_owner(tmp_path / "second")

        assert paths.IsolatedEnvDir(env_dir).owner_location == paths.physical_location(tmp_path / "second")

    def test_an_unreadable_mount_table_leaves_a_legacy_stamp(self, tmp_path: Path) -> None:
        env_dir, owner = tmp_path / "slug", tmp_path / "checkout"
        with patch.object(paths, "physical_location", return_value=None):
            paths.IsolatedEnvDir(env_dir).stamp_owner(owner)

        assert paths.IsolatedEnvDir(env_dir).owner == owner
        assert paths.IsolatedEnvDir(env_dir).owner_location is None


class TestControlStateLivesInItsVolume:
    """The real install's control state resolves into the control-state volume; every private copy does not.

    The split is what lets one machine hold a container-owned control state AND
    the per-worktree isolated dirs that must keep sitting beside their own data dir.
    """

    def test_the_canonical_data_dir_resolves_into_the_control_state_volume(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        volume = tmp_path / "control-db"
        monkeypatch.setenv(paths.CONTROL_DB_DIR_ENV, str(volume))

        resolved = paths.control_state_dir_in(paths._TRUE_CANONICAL_DATA_DIR, env=os.environ)

        assert resolved == volume

    def test_a_child_home_uses_its_own_canonical_dir_after_parent_import(self, tmp_path: Path) -> None:
        home = tmp_path / "child-home"
        volume = tmp_path / "control-db"
        env = {paths.CONTROL_DB_DIR_ENV: str(volume)}

        assert paths.control_state_dir_in(home / ".local" / "share" / "teatree", env=env, home=home) == volume
        sandbox = tmp_path / "sandbox" / "teatree"
        assert paths.control_state_dir_in(sandbox, env=env, home=home) == sandbox

    def test_an_isolated_worktree_dir_keeps_its_state_beside_itself(self, tmp_path: Path) -> None:
        isolated = tmp_path / "teatree-worktrees" / "abc123"

        assert paths.control_state_dir_in(isolated, env={}) == isolated

    def test_an_explicit_xdg_sandbox_keeps_its_state_beside_itself(self, tmp_path: Path) -> None:
        sandbox = tmp_path / "sandbox" / "teatree"

        assert paths.control_state_dir_in(sandbox, env={}) == sandbox

    def test_the_volume_directory_is_not_derived_from_home(self) -> None:
        # A home-derived default would exist on the host too, which is precisely what
        # must not happen: the path has to be unreachable outside the container.
        assert Path.home() not in paths.DEFAULT_CONTROL_DB_DIR.parents
        assert paths.control_db_dir({}) == paths.DEFAULT_CONTROL_DB_DIR

    def test_the_env_override_wins(self, tmp_path: Path) -> None:
        assert paths.control_db_dir({paths.CONTROL_DB_DIR_ENV: str(tmp_path)}) == tmp_path

    def test_a_blank_env_override_falls_back_to_the_default(self) -> None:
        assert paths.control_db_dir({paths.CONTROL_DB_DIR_ENV: "   "}) == paths.DEFAULT_CONTROL_DB_DIR


class TestPrimaryDataDirIsNotTheControlStateVolume:
    """Two different filesystems, so the primary data dir must never be derived from the control state volume."""

    def test_the_primary_data_dir_stays_on_the_bind_mounted_tree(self, tmp_path: Path) -> None:
        env = {paths.CONTROL_DB_DIR_ENV: "/var/lib/teatree/control-db"}

        assert paths.primary_data_dir(env, home=tmp_path) == tmp_path / ".local" / "share" / "teatree"

    def test_the_canonical_data_dir_and_its_control_state_diverge(self) -> None:
        assert paths.control_state_dir_in(paths._TRUE_CANONICAL_DATA_DIR, env={}) == paths.DEFAULT_CONTROL_DB_DIR
        assert paths.DEFAULT_CONTROL_DB_DIR != paths._TRUE_CANONICAL_DATA_DIR


class TestAStampThatIsNotTextIsAnUnreadableStamp:
    """An undecodable stamp reads as ``None``, never as an error that ends a reaper pass or settings import."""

    def test_the_owner_reads_as_none(self, tmp_path: Path) -> None:
        (tmp_path / paths.OWNER_STAMP_NAME).write_bytes(b"\xff\xfe not utf-8")

        assert paths.IsolatedEnvDir(tmp_path).owner is None

    def test_the_owner_location_reads_as_none(self, tmp_path: Path) -> None:
        (tmp_path / paths.OWNER_LOCATION_NAME).write_bytes(b"\xff\xfe not utf-8")

        assert paths.IsolatedEnvDir(tmp_path).owner_location is None

    def test_stamping_a_dir_that_holds_one_does_not_raise(self, tmp_path: Path) -> None:
        (tmp_path / paths.OWNER_STAMP_NAME).write_bytes(b"\xff\xfe not utf-8")

        paths.IsolatedEnvDir(tmp_path).stamp_owner(tmp_path / "checkout")

        assert paths.IsolatedEnvDir(tmp_path).owner is None, (
            "the unreadable stamp is left for an operator, not overwritten"
        )
