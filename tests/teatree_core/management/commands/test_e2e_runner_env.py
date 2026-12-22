"""The runner owns target propagation, the artifacts dir, and the evidence flag."""

import contextlib
from collections.abc import Callable, Mapping
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import NamedTuple
from unittest.mock import patch

import pytest
from django.core.management import call_command

from teatree.core.e2e_scenario import E2eExtrasContext
from teatree.core.management.commands import _e2e_run_result
from teatree.core.management.commands import _e2e_runners as _runners
from teatree.deploy_roles import KUBERNETES_HOST_VARIABLE
from teatree.utils.host_os import running_in_a_container
from tests._overlay_hooks import hooked, stub_overlay
from tests.teatree_core.management_commands._overlays import FULL_OVERLAY, FullE2E, FullMetadata, _patch_overlays


class _EchoE2E:
    """An overlay e2e seam that echoes the resolved context into env vars."""

    def env_extras(self, env_cache: dict[str, str], *, context: E2eExtrasContext) -> dict[str, str]:
        _ = env_cache
        return {
            "SEEN_TARGET": context.target,
            "SEEN_ARTIFACTS": context.artifacts_dir,
            "SEEN_SPEC": context.spec_path,
            "SEEN_COMPOSE": context.compose_project,
            "SEEN_BASE_URL": context.base_url,
        }


class _LocalModeE2E:
    def env_extras(self, env_cache: dict[str, str], *, context: E2eExtrasContext) -> dict[str, str]:
        _ = env_cache
        assert context.target == "local"
        return {
            "E2E_TARGET": "local",
            "E2E_TENANT": "derived-local",
            "E2E_ACME_PASSWORD": "local-password",
        }


class _PreloadE2E:
    def env_extras(self, env_cache: dict[str, str], *, context: E2eExtrasContext) -> dict[str, str]:
        _ = env_cache, context
        return {"NODE_OPTIONS": "--require=/preload.cjs"}


def _echo_overlay() -> object:
    return hooked(SimpleNamespace(), _EchoE2E())


def _build(**ctx_kwargs: object) -> dict[str, str]:
    context = _runners.E2eEnvContext(env_cache_override={}, **ctx_kwargs)
    with patch.object(_runners, "get_overlay", _echo_overlay):
        return _runners.build_e2e_env("http://localhost:4200", target="local", context=context)


class TestOverlayNodeFlagsJoinTheCallers:
    @pytest.mark.parametrize(
        ("callers", "expected"),
        [
            ("--max-old-space-size=4096", "--max-old-space-size=4096 --require=/preload.cjs"),
            ("", "--require=/preload.cjs"),
        ],
        ids=["the caller has flags", "the caller has none"],
    )
    def test_the_overlays_node_options_are_appended_to_the_callers(
        self, monkeypatch: pytest.MonkeyPatch, callers: str, expected: str
    ) -> None:
        monkeypatch.setenv("NODE_OPTIONS", callers)
        context = _runners.E2eEnvContext(env_cache_override={})

        with patch.object(_runners, "get_overlay", return_value=hooked(SimpleNamespace(), _PreloadE2E())):
            env = _runners.build_e2e_env("http://localhost:4200", target="local", context=context)

        assert env["NODE_OPTIONS"] == expected


class TestArtifactsDirExport:
    def test_exports_artifacts_dir_when_set(self) -> None:
        env = _build(artifacts_dir="/tk/.t3-cache/artifacts")
        assert env[_runners.ARTIFACTS_ENV] == "/tk/.t3-cache/artifacts"

    def test_omits_artifacts_dir_when_empty(self) -> None:
        env = _build(artifacts_dir="")
        assert _runners.ARTIFACTS_ENV not in env


class TestEvidenceFlag:
    def test_managed_run_sets_evidence_flag(self) -> None:
        env = _build(capture_evidence=True)
        assert env[_runners.CAPTURE_EVIDENCE_ENV] == "1"

    def test_no_evidence_omits_the_flag(self) -> None:
        env = _build(capture_evidence=False)
        assert _runners.CAPTURE_EVIDENCE_ENV not in env


class TestTargetReachesTheSeam:
    def test_resolved_context_is_handed_to_env_extras(self) -> None:
        env = _build(artifacts_dir="/tk/a", test_path="e2e/login.spec.ts", compose_project="backend-wt7")
        # The overlay read the SAME target core routed at — not a BASE_URL guess.
        assert env["SEEN_TARGET"] == "local"
        assert env["SEEN_ARTIFACTS"] == "/tk/a"
        assert env["SEEN_SPEC"] == "e2e/login.spec.ts"
        assert env["SEEN_COMPOSE"] == "backend-wt7"

    def test_resolved_base_url_reaches_env_extras(self) -> None:
        # The seam context must carry the SAME BASE_URL the subprocess env gets —
        # an overlay reading os.environ instead sees the host process's env, not
        # this one, and can silently miss it (deferred fix from the last review).
        env = _build()
        assert env["SEEN_BASE_URL"] == "http://localhost:4200"

    def test_a_plain_local_run_keeps_the_callers_explicit_credentials(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("E2E_TENANT", "chosen-tenant")
        monkeypatch.setenv("E2E_ACME_PASSWORD", "chosen-password")
        monkeypatch.setenv("E2E_SELFSERVICE_USER", "chosen-user")
        context = _runners.E2eEnvContext(env_cache_override={}, run_target="local")

        with patch.object(_runners, "get_overlay", return_value=hooked(SimpleNamespace(), _LocalModeE2E())):
            env = _runners.build_e2e_env("http://localhost:4200", target="local", context=context)

        assert env["E2E_TENANT"] == "chosen-tenant"
        assert env["E2E_ACME_PASSWORD"] == "chosen-password"
        assert env["E2E_SELFSERVICE_USER"] == "chosen-user"

    def test_a_stack_run_drops_remote_secrets_and_keeps_the_chosen_identity(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("E2E_TARGET", "dev")
        monkeypatch.setenv("E2E_TENANT", "ambient-remote")
        monkeypatch.setenv("E2E_ACME_PASSWORD", "remote-password")
        monkeypatch.setenv("E2E_SELFSERVICE_USER", "chosen-user")
        context = _runners.E2eEnvContext(env_cache_override={}, run_target="stack")

        with patch.object(_runners, "get_overlay", return_value=hooked(SimpleNamespace(), _LocalModeE2E())):
            env = _runners.build_e2e_env("http://localhost:4200", target="local", context=context)

        assert env["T3_E2E_TARGET"] == "local"
        assert env["E2E_TARGET"] == "local"
        assert env["E2E_TENANT"] == "derived-local"
        assert env["E2E_ACME_PASSWORD"] == "local-password"
        assert env["E2E_SELFSERVICE_USER"] == "chosen-user"


class TestArtifactsRootDerivation:
    def test_root_is_out_of_repo_sibling(self) -> None:
        root = _runners.e2e_artifacts_root("/work/ticket-42/backend")
        assert root == Path("/work/ticket-42/.t3-cache/artifacts")


class TestRefuseArtifactsDirInRepo:
    def test_refuses_dir_inside_a_git_working_tree(self, tmp_path: Path) -> None:
        repo = tmp_path / "product"
        (repo / ".git").mkdir(parents=True)
        inside = repo / "artifacts"
        inside.mkdir()
        with pytest.raises(_runners.ArtifactsDirInRepoError):
            _runners.refuse_artifacts_dir_in_repo(inside)

    def test_allows_dir_outside_every_repo(self, tmp_path: Path) -> None:
        outside = tmp_path / "ticket" / ".t3-cache" / "artifacts"
        outside.mkdir(parents=True)
        _runners.refuse_artifacts_dir_in_repo(outside)  # no raise


class TestProjectRunnerManagedEnv:
    def test_managed_env_carries_artifacts_and_evidence(self) -> None:
        opts = _runners.ProjectRunOptions(resolved_target="dev", artifacts_dir="/tk/a", capture_evidence=True)
        env = _runners._managed_run_env(opts, "e2e.settings")
        assert env["T3_E2E_TARGET"] == "dev"
        assert env[_runners.ARTIFACTS_ENV] == "/tk/a"
        assert env[_runners.CAPTURE_EVIDENCE_ENV] == "1"

    def test_docker_flags_carry_the_managed_vars(self) -> None:
        opts = _runners.ProjectRunOptions(resolved_target="local", artifacts_dir="/tk/a", capture_evidence=False)
        flags = _runners._docker_managed_env_flags(opts)
        assert "T3_E2E_TARGET=local" in flags
        assert f"{_runners.ARTIFACTS_ENV}=/tk/a" in flags
        assert all("CAPTURE_EVIDENCE" not in f for f in flags)


_DASH_CONFIG = {
    "runner": "project",
    "test_dir": "e2e/dash",
    "settings_module": "e2e.dash.settings",
    "pytest_args": "-n0 -p no:randomly",
}


_COMPOSE = _runners.ProjectRunOptions(docker=True)
_IN_PROCESS = _runners.ProjectRunOptions(docker=False)


class _SuiteRun(NamedTuple):
    argv: list[str]
    cwd: str
    volume_mode: int | None
    read_reports: list[Path]


def _run_suite(
    checkout: Path,
    options: _runners.ProjectRunOptions,
    *,
    pod: bool = False,
    code: int = 0,
    config: Mapping[str, str] = _DASH_CONFIG,
) -> _SuiteRun:
    volume_modes: list[int] = []

    def run_pytest(argv: list[str], *, observe_stdout: Callable[[str], None], **_kwargs: object) -> int:
        if "--volume" in argv:
            volume_modes.append(Path(argv[argv.index("--volume") + 1].split(":")[0]).stat().st_mode & 0o777)
        observe_stdout("collected 1 item")
        observe_stdout("1 failed in 0.1s" if code else "1 passed in 0.1s")
        return code

    overlay = stub_overlay(get_e2e_config=lambda: dict(config))
    env = {KUBERNETES_HOST_VARIABLE: "10.0.0.1"} if pod else {}
    read: list[Path] = []
    with (
        patch.object(_runners, "get_overlay", return_value=overlay),
        patch.object(_runners, "_project_worktree_path", return_value=str(checkout)),
        patch.object(
            _runners, "running_in_a_container", partial(running_in_a_container, (), env=env, proc_root=checkout)
        ),
        patch.object(_e2e_run_result, "run_streamed", side_effect=run_pytest) as run,
        patch.object(_e2e_run_result, "read_junit_cases", side_effect=lambda report: read.append(report) or []),
        contextlib.suppress(SystemExit),
    ):
        _runners.run_project_suite(options, write_err=lambda _msg: None)
    return _SuiteRun(run.call_args.args[0], str(run.call_args.kwargs["cwd"]), next(iter(volume_modes), None), read)


class TestProjectSuiteCommand:
    def test_pod_runs_the_project_suite_directly(self, tmp_path: Path) -> None:
        (tmp_path / "dev").mkdir()
        (tmp_path / "dev" / "docker-compose.yml").touch()
        argv = _run_suite(tmp_path, _COMPOSE, pod=True).argv
        assert argv[:4] == ["uv", "run", "pytest", "e2e/dash"]

    def test_in_process_run_passes_the_settings_as_ds_and_the_overlay_pytest_args(self, tmp_path: Path) -> None:
        (tmp_path / "e2e" / "dash").mkdir(parents=True)
        argv, cwd, _, _ = _run_suite(tmp_path, _IN_PROCESS)
        assert argv[:4] == ["uv", "run", "pytest", "e2e/dash"]
        assert "--ds=e2e.dash.settings" in argv
        assert argv[argv.index("--ds=e2e.dash.settings") + 1 :][:3] == ["-n0", "-p", "no:randomly"]
        assert not any("DJANGO_SETTINGS_MODULE=" in token for token in argv)
        assert cwd == str(tmp_path)
        assert Path(argv[-1].removeprefix("--junitxml=")).is_absolute()

    @pytest.mark.parametrize("selection", ["", "e2e/dash", "e2e/dash/test_dashboard.py::test_dashboard"])
    def test_compose_runs_the_selected_suite_relative_to_its_mount(self, tmp_path: Path, selection: str) -> None:
        suite = tmp_path / "e2e" / "dash"
        suite.mkdir(parents=True)
        (suite / "test_dashboard.py").touch()
        (tmp_path / "dev").mkdir()
        (tmp_path / "dev" / "docker-compose.yml").write_text("services: {}\n")
        options = _runners.ProjectRunOptions(docker=True, test_path=f"{tmp_path}/{selection}" if selection else "")
        run = _run_suite(tmp_path, options)
        argv = run.argv
        assert argv[:2] == ["docker", "compose"]
        tail = argv[argv.index("e2e") + 1 :]
        report_directory, mounted = argv[argv.index("--volume") + 1].split(":")
        assert Path(report_directory).is_absolute()
        assert tail[:-1] == [selection or "e2e/dash", "--ds=e2e.dash.settings", "-n0", "-p", "no:randomly"]
        assert tail[-1].startswith(f"--junitxml={mounted}/")

    def test_compose_run_names_a_report_another_uid_can_write_but_no_one_can_list(self, tmp_path: Path) -> None:
        (tmp_path / "dev").mkdir()
        (tmp_path / "dev" / "docker-compose.yml").write_text("services: {}\n")
        first, second = _run_suite(tmp_path, _COMPOSE, code=1), _run_suite(tmp_path, _COMPOSE, code=1)

        assert first.volume_mode == 0o733
        assert first.read_reports[0].name != second.read_reports[0].name
        assert f"/{first.read_reports[0].name}" in first.argv[-1]

    def test_a_report_the_project_names_is_the_one_read(self, tmp_path: Path) -> None:
        config = {**_DASH_CONFIG, "pytest_args": "-n0 --junitxml reports/e2e.xml"}
        run = _run_suite(tmp_path, _IN_PROCESS, code=1, config=config)

        assert [arg for arg in run.argv if arg.startswith("--junit")] == ["--junitxml"]
        assert run.read_reports == [tmp_path / "reports" / "e2e.xml"]

    def test_a_compose_run_keeps_the_projects_report_and_reads_none_it_cannot_reach(self, tmp_path: Path) -> None:
        (tmp_path / "dev").mkdir()
        (tmp_path / "dev" / "docker-compose.yml").write_text("services: {}\n")
        config = {**_DASH_CONFIG, "pytest_args": "--junit-xml=/reports/e2e.xml"}
        run = _run_suite(tmp_path, _COMPOSE, code=1, config=config)

        assert [arg for arg in run.argv if arg.startswith("--junit")] == ["--junit-xml=/reports/e2e.xml"]
        assert run.read_reports == []


@pytest.mark.parametrize("symlinked", [False, True], ids=["regular-spec", "symlinked-spec"])
def test_an_absolute_project_suite_with_a_missing_lane_is_refused(tmp_path: Path, *, symlinked: bool) -> None:
    suite = tmp_path / "e2e" / "dash"
    suite.mkdir(parents=True)
    spec = suite / "test_dashboard.py"
    if symlinked:
        impl = tmp_path / "support" / spec.name
        impl.parent.mkdir()
        impl.write_text("def test_dashboard(): pass\n")
        spec.symlink_to(impl)
    else:
        spec.touch()
    with (
        _patch_overlays(FULL_OVERLAY),
        patch.object(FullMetadata, "get_e2e_config", return_value={**_DASH_CONFIG, "test_dir": str(suite)}),
        patch.object(FullE2E, "spec_paths", return_value=("e2e/dash/test_dashboard.py",)),
        patch.object(FullE2E, "run_provenance", return_value="dash"),
        patch.object(_runners, "_project_worktree_path", return_value=str(tmp_path)),
        patch.object(_e2e_run_result, "run_streamed", return_value=1) as run,
        pytest.raises(SystemExit) as refused,
    ):
        call_command("e2e", "project", target="dev", docker=False)

    assert refused.value.code == 2
    run.assert_not_called()
