"""``t3 tool verify-gates`` runs every CI-gated stage AND discloses the tree it measured.

Meta-test pinning two contracts. First the CI-parity one: a bare ``prek run
--all-files`` only fires the commit-stage hooks, so the push-stage gates CI
re-runs (comment-density, doc-update, ensure-pr, the foreign-MR push guard) and
the manual-stage hooks CI runs as jobs (test-path-mirror) are structurally skipped.

Second, the venue one: the command takes no target, so run from a main
clone it grades the default branch rather than the branch under review and still
exits 0 — a reviewer handing back that exit code reports a green for a tree
nobody asked about. Every run must name the sha it measured, refuse a clean main
clone on its default branch, honour ``--expect-sha``, and name the CI jobs no
local hook covers.
"""

import json
import os
import signal
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml
from typer.testing import CliRunner

from teatree.cli import app
from teatree.cli.verify_gates import (
    CHEAP_GATE_HOOKS,
    CI_JOB_MANUAL_HOOKS,
    UNCOVERED_CI_JOBS,
    _declared_manual_hooks,
    _prek_config,
    _resource_refusal,
    _stage_commands,
)
from teatree.config.control_database import URL_SETTING
from teatree.quality.changed_set import ChangedSet, ChangeEntry
from teatree.quality.gate_receipt import write_gate_receipt
from tests._control_store import ControlStore
from tests._git_repo import make_git_repo, run_git

runner = CliRunner()


@pytest.fixture(autouse=True)
def _no_real_gate_receipt():
    with patch("teatree.cli.verify_gates.write_gate_receipt"):
        yield


def test_resource_preflight_measures_disk_and_memory(tmp_path: Path) -> None:
    with (
        patch("teatree.cli.verify_gates.free_bytes", return_value=1024**3),
        patch("teatree.cli.verify_gates.read_ram_headroom") as memory,
    ):
        assert "disk" in _resource_refusal(tmp_path)
        memory.assert_not_called()
    with (
        patch("teatree.cli.verify_gates.free_bytes", return_value=8 * 1024**3),
        patch("teatree.cli.verify_gates.read_ram_headroom", return_value=SimpleNamespace(available_mib=900)),
    ):
        assert "memory" in _resource_refusal(tmp_path)
    with (
        patch("teatree.cli.verify_gates.free_bytes", return_value=8 * 1024**3),
        patch("teatree.cli.verify_gates.read_ram_headroom", return_value=SimpleNamespace(available_mib=8192)),
    ):
        assert _resource_refusal(tmp_path) == ""


def _calls(mock) -> list[list[str]]:
    return [list(call.args[0]) for call in mock.call_args_list]


def _changed(*paths: str) -> ChangedSet:
    return ChangedSet(tuple(ChangeEntry("M", path) for path in paths), "origin/main")


def _text(result) -> str:
    """Everything the run wrote — verify-gates reports on stderr."""
    try:
        return result.output + result.stderr
    except ValueError:
        return result.output


@pytest.fixture
def main_clone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A clean primary clone on its default branch — the false-green venue."""
    clone = make_git_repo(tmp_path / "clone")
    monkeypatch.chdir(clone)
    return clone


@pytest.fixture
def worktree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A linked worktree on a feature branch — where a ticket is actually graded."""
    clone = make_git_repo(tmp_path / "clone")
    checkout = tmp_path / "wt"
    run_git(clone, "worktree", "add", "-b", "feature", str(checkout))
    (checkout / "README.md").write_text("test checkout\n", encoding="utf-8")
    run_git(checkout, "add", "README.md")
    run_git(checkout, "commit", "-q", "-m", "add README")
    monkeypatch.chdir(checkout)
    return checkout


def _head_sha(repo: Path) -> str:
    return run_git(repo, "rev-parse", "HEAD")


def _make_feature_worktree(tmp_path: Path, name: str) -> Path:
    """A linked worktree on a feature branch, independent of the process cwd."""
    clone = make_git_repo(tmp_path / f"{name}-clone")
    checkout = tmp_path / name
    run_git(clone, "worktree", "add", "-b", f"{name}-feature", str(checkout))
    (checkout / "README.md").write_text("test checkout\n", encoding="utf-8")
    run_git(checkout, "add", "README.md")
    run_git(checkout, "commit", "-q", "-m", "add README")
    return checkout


def _write_prek_config(repo: Path, *hooks: dict[str, object], **top_level: object) -> None:
    config = {**top_level, "repos": [{"repo": "local", "hooks": list(hooks)}]}
    (repo / ".pre-commit-config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")


def _write_prek_toml(repo: Path, *hooks: dict[str, object]) -> None:
    lines = ["[[repos]]", 'repo = "local"']
    for hook in hooks:
        lines += ["[[repos.hooks]]", *(f"{key} = {json.dumps(value)}" for key, value in hook.items())]
    (repo / "prek.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _hook(hook_id: str, **fields: object) -> dict[str, object]:
    return {"id": hook_id, "name": hook_id, "entry": "true", "language": "system", **fields}


def _manual_hook(hook_id: str) -> dict[str, object]:
    return _hook(hook_id, stages=["manual"])


def _manual_selectors(run) -> list[list[str]]:
    """The CI-job hook ids each manual-stage prek call selected."""
    manual = [c for c in _calls(run) if c[-2:] == ["--hook-stage", "manual"]]
    return [[arg for arg in call if arg in CI_JOB_MANUAL_HOOKS] for call in manual]


@pytest.fixture
def _healthy_resource_preflight() -> Iterator[None]:
    with patch("teatree.cli.verify_gates._resource_refusal", return_value=""):
        yield


class TestVerifyGatesRunsBothStages:
    @pytest.fixture(autouse=True)
    def _healthy_gate_host(self, worktree: Path) -> Iterator[None]:
        with (
            patch("teatree.cli.verify_gates._timeout_available", return_value=True),
            patch("teatree.cli.verify_gates._resource_refusal", return_value=""),
        ):
            yield

    def test_refuses_low_disk_before_launching_prek(self) -> None:
        with (
            patch("teatree.cli.verify_gates._prek_available", return_value=True),
            patch("teatree.cli.verify_gates._resource_refusal", return_value="disk: 1 GiB free below 4 GiB floor"),
            patch("teatree.cli.verify_gates.run_streamed") as run,
        ):
            result = runner.invoke(app, ["tool", "verify-gates"])
        assert result.exit_code == 1
        assert "disk: 1 GiB free below 4 GiB floor" in result.output
        run.assert_not_called()

    def _under_the_memory_floor(self, *, cheap_exit: int) -> tuple[object, list[list[str]], list[tuple[str, str]]]:
        with (
            patch("teatree.cli.verify_gates._prek_available", return_value=True),
            patch(
                "teatree.cli.verify_gates._resource_refusal",
                return_value="memory: 900 MiB available below 2048 MiB floor",
            ),
            patch("teatree.cli.verify_gates.run_streamed", return_value=cheap_exit) as run,
            patch("teatree.cli.verify_gates._record") as record,
        ):
            result = runner.invoke(app, ["tool", "verify-gates"])
        return result, _calls(run), [(call.args[1], call.args[2]) for call in record.call_args_list]

    def test_the_memory_floor_still_runs_the_cheap_gates_and_stays_incomplete(self) -> None:
        result, calls, receipts = self._under_the_memory_floor(cheap_exit=0)

        assert result.exit_code == 1
        assert "memory: 900 MiB available below 2048 MiB floor" in result.output
        [cheap] = calls
        assert [arg for arg in cheap if arg in CHEAP_GATE_HOOKS] == list(CHEAP_GATE_HOOKS)
        assert "--hook-stage" not in cheap
        assert receipts[-1][0] == "incomplete"
        assert "cheap gates passed" in receipts[-1][1]

    def test_a_cheap_gate_failing_under_the_memory_floor_is_named_failed(self) -> None:
        result, _, receipts = self._under_the_memory_floor(cheap_exit=1)

        assert result.exit_code == 1
        assert "FAILED cheap gate(s)" in result.output
        assert receipts[-1] == ("incomplete", receipts[-1][1])
        assert "cheap gates failed" in receipts[-1][1]

    def test_stage_children_never_see_the_live_control_database(
        self, control_store: ControlStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        live = tmp_path / "live-control"
        live.mkdir()
        monkeypatch.setenv("T3_CONTROL_DB_DIR", str(live))
        monkeypatch.setenv("DATABASE_URL", control_store.url)
        monkeypatch.setenv("XDG_DATA_HOME", str(live))

        with (
            patch("teatree.cli.verify_gates._prek_available", return_value=True),
            patch("teatree.cli.verify_gates.changed_paths", return_value=_changed("README.md")),
            patch("teatree.cli.verify_gates.run_streamed", return_value=0) as run,
        ):
            result = runner.invoke(app, ["tool", "verify-gates"])
        assert result.exit_code == 0, _text(result)
        assert len(run.call_args_list) >= 2
        for call in run.call_args_list:
            env = call.kwargs["env"]
            private_root = Path(env["XDG_DATA_HOME"])
            assert private_root != live
            assert Path(env["T3_CONTROL_DB_DIR"]).is_relative_to(private_root)
            assert URL_SETTING not in env
            assert "DATABASE_URL" not in env
            assert not private_root.exists()

    def test_invokes_push_stage_hooks_not_just_commit(self) -> None:
        with (
            patch("teatree.cli.verify_gates._prek_available", return_value=True),
            patch("teatree.cli.verify_gates._timeout_available", return_value=True),
            patch("teatree.cli.verify_gates.changed_paths", return_value=_changed("README.md")),
            patch("teatree.cli.verify_gates.run_streamed", return_value=0) as run,
        ):
            result = runner.invoke(app, ["tool", "verify-gates"])
        assert result.exit_code == 0
        calls = _calls(run)
        assert all(c[:3] == ["timeout", "--signal=TERM", "--kill-after=15s"] and c[3].endswith("s") for c in calls)
        assert any(c[4:] == ["prek", "run", "--files", "README.md"] for c in calls)
        # One push-stage run — the gate CI re-runs that the bare run skips.
        push = [c for c in calls if "--hook-stage" in c]
        assert push, "verify-gates must invoke the push stage"
        assert push[0][-2:] == ["--hook-stage", "pre-push"]

    def test_pre_push_deadline_includes_shared_lock_wait(self, tmp_path: Path) -> None:
        stages, _ = _stage_commands(["--all-files"], tmp_path, tmp_path, ["prek"])
        push = next(command for label, command in stages if label.startswith("pre-push"))
        assert push[:4] == ["timeout", "--signal=TERM", "--kill-after=15s", "2100s"]

    def test_invokes_the_manual_stage_hooks_ci_gates_on(self, worktree: Path) -> None:
        """CI's test-path-mirror job runs a ``stages: [manual]`` hook no commit/push run fires."""
        _write_prek_config(worktree, *(_manual_hook(hook) for hook in CI_JOB_MANUAL_HOOKS))
        with (
            patch("teatree.cli.verify_gates._prek_available", return_value=True),
            patch("teatree.cli.verify_gates._timeout_available", return_value=True),
            patch("teatree.cli.verify_gates.changed_paths", return_value=_changed("README.md")),
            patch("teatree.cli.verify_gates.run_streamed", return_value=0) as run,
        ):
            result = runner.invoke(app, ["tool", "verify-gates"])
        assert result.exit_code == 0
        manual = [c for c in _calls(run) if c[-2:] == ["--hook-stage", "manual"]]
        assert len(manual) == 1, "verify-gates must invoke the manual stage once"
        assert "test-path-mirror" in manual[0]

    def test_repo_declaring_no_ci_job_hook_skips_the_manual_stage(self, worktree: Path) -> None:
        """A selector naming no declared hook makes prek exit 1, so the stage must not run at all."""
        _write_prek_config(worktree, _hook("ruff"))
        with (
            patch("teatree.cli.verify_gates._prek_available", return_value=True),
            patch("teatree.cli.verify_gates.run_streamed", return_value=0) as run,
        ):
            result = runner.invoke(app, ["tool", "verify-gates"])
        assert result.exit_code == 0, _text(result)
        assert len(_calls(run)) == 2
        assert not [c for c in _calls(run) if "manual" in c], "no hook declared, so no manual-stage run"
        assert "manual (CI-job hooks) skipped" in _text(result)
        summaries = [line for line in _text(result).splitlines() if "all gate stages green" in line]
        assert summaries
        assert all("manual" not in line for line in summaries), "a green summary must not claim a stage never run"

    def test_manual_stage_selects_only_the_declared_ci_job_hooks(self, worktree: Path) -> None:
        _write_prek_config(worktree, _hook("test-path-mirror", stages=["manual"]))
        with (
            patch("teatree.cli.verify_gates._prek_available", return_value=True),
            patch("teatree.cli.verify_gates.run_streamed", return_value=0) as run,
        ):
            result = runner.invoke(app, ["tool", "verify-gates"])
        assert result.exit_code == 0, _text(result)
        (manual,) = [c for c in _calls(run) if c[-2:] == ["--hook-stage", "manual"]]
        assert "test-path-mirror" in manual
        assert "test-shape" not in manual

    @pytest.mark.parametrize(
        ("declared", "selected"),
        [(("test-path-mirror",), [["test-path-mirror"]]), ((), [])],
        ids=["toplevel-declares-mirror", "toplevel-declares-none"],
    )
    def test_run_from_a_subdirectory_reads_the_toplevel_config(
        self, worktree: Path, declared: tuple[str, ...], selected: list[list[str]]
    ) -> None:
        """Prek run from a subdirectory loads the toplevel config, so the selectors must come from it too."""
        _write_prek_config(worktree, _hook("ruff"), *(_manual_hook(hook) for hook in declared))
        (worktree / "docs").mkdir()
        with (
            patch("teatree.cli.verify_gates._prek_available", return_value=True),
            patch("teatree.cli.verify_gates.run_streamed", return_value=0) as run,
        ):
            result = runner.invoke(app, ["tool", "verify-gates", "--repo", str(worktree / "docs")])
        assert result.exit_code == 0, _text(result)
        assert _manual_selectors(run) == selected

    @pytest.mark.parametrize(
        ("declared", "selected"),
        [(("test-path-mirror",), [["test-path-mirror"]]), ((), [])],
        ids=["declares-mirror", "declares-none"],
    )
    def test_prek_toml_only_repo_is_read(
        self, worktree: Path, declared: tuple[str, ...], selected: list[list[str]]
    ) -> None:
        _write_prek_toml(worktree, _hook("ruff"), *(_manual_hook(hook) for hook in declared))
        with (
            patch("teatree.cli.verify_gates._prek_available", return_value=True),
            patch("teatree.cli.verify_gates.run_streamed", return_value=0) as run,
        ):
            result = runner.invoke(app, ["tool", "verify-gates"])
        assert result.exit_code == 0, _text(result)
        assert _manual_selectors(run) == selected

    @pytest.mark.parametrize(
        ("hooks", "top_level"),
        [
            ((), {}),
            ((_hook("test-shape", stages=["pre-commit"]),), {}),
            ((_hook("test-path-mirror"), _hook("test-shape")), {"default_stages": ["pre-commit"]}),
        ],
        ids=["no-hooks", "ci-job-hook-at-commit-only", "default-stages-exclude-manual"],
    )
    def test_readable_config_that_declares_no_hook_selects_none(
        self, worktree: Path, hooks: tuple[dict[str, object], ...], top_level: dict[str, object]
    ) -> None:
        _write_prek_config(worktree, *hooks, **top_level)
        with (
            patch("teatree.cli.verify_gates._prek_available", return_value=True),
            patch("teatree.cli.verify_gates.run_streamed", return_value=0) as run,
        ):
            result = runner.invoke(app, ["tool", "verify-gates"])
        assert result.exit_code == 0, _text(result)
        assert _manual_selectors(run) == []
        assert "manual (CI-job hooks) skipped" in _text(result)

    @pytest.mark.parametrize(
        "raw", [None, b"repos: [\n", b"- a list\n"], ids=["missing-config", "malformed-config", "non-mapping-config"]
    )
    def test_config_that_cannot_be_read_still_selects_every_hook(self, worktree: Path, raw: bytes | None) -> None:
        """Reading "no hooks" into a config nobody could parse would skip CI's gates; prek's own error stays red."""
        if raw is not None:
            (worktree / ".pre-commit-config.yaml").write_bytes(raw)
        with (
            patch("teatree.cli.verify_gates._prek_available", return_value=True),
            patch("teatree.cli.verify_gates.run_streamed", return_value=0) as run,
        ):
            result = runner.invoke(app, ["tool", "verify-gates"])
        assert result.exit_code == 0, _text(result)
        assert _manual_selectors(run) == [list(CI_JOB_MANUAL_HOOKS)]
        assert "manual (CI-job hooks) skipped" not in _text(result)

    def test_config_lookup_error_cannot_earn_green_from_lower_priority_config(
        self, worktree: Path, capfd: pytest.CaptureFixture[str]
    ) -> None:
        _write_prek_config(
            worktree,
            _hook("commit-check", stages=["pre-commit"], always_run=True, pass_filenames=False),
            _hook("push-check", stages=["pre-push"], always_run=True, pass_filenames=False),
            *(_manual_hook(name) for name in CI_JOB_MANUAL_HOOKS),
        )
        (worktree / "prek.toml").symlink_to("prek.toml")
        run_git(worktree, "add", ".pre-commit-config.yaml", "prek.toml")
        run_git(worktree, "commit", "-qm", "gate configs")
        write_gate_receipt(worktree, state="green", reason="previous verification")

        with patch("teatree.cli.verify_gates.write_gate_receipt", new=write_gate_receipt):
            result = runner.invoke(app, ["tool", "verify-gates", "--repo", str(worktree)])

        output = capfd.readouterr().out
        assert all(name in output for name in ("commit-check", "push-check", *CI_JOB_MANUAL_HOOKS))
        assert result.exit_code == 1, _text(result)
        assert "could not locate the hook config" in _text(result)
        assert "all gate stages green" not in _text(result)
        receipt_path = worktree / run_git(worktree, "rev-parse", "--git-path", "t3/verify-gates.json")
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        assert receipt["state"] == "incomplete"
        assert "could not locate the hook config" in receipt["reason"]

    def test_config_change_falls_back_to_all_files(self) -> None:
        with (
            patch("teatree.cli.verify_gates._prek_available", return_value=True),
            patch("teatree.cli.verify_gates._timeout_available", return_value=True),
            patch("teatree.cli.verify_gates.changed_paths", return_value=_changed("pyproject.toml")),
            patch("teatree.cli.verify_gates.run_streamed", return_value=0) as run,
        ):
            result = runner.invoke(app, ["tool", "verify-gates"])
        assert result.exit_code == 0
        assert all("--all-files" in c for c in _calls(run))

    def test_timeout_is_incomplete_not_green(self) -> None:
        with (
            patch("teatree.cli.verify_gates._prek_available", return_value=True),
            patch("teatree.cli.verify_gates._timeout_available", return_value=True),
            patch("teatree.cli.verify_gates.changed_paths", return_value=_changed("README.md")),
            patch("teatree.cli.verify_gates.run_streamed", side_effect=[124, 0, 0]),
        ):
            result = runner.invoke(app, ["tool", "verify-gates"])
        assert result.exit_code == 1
        assert "INCOMPLETE" in result.output

    def test_deadline_includes_load_and_the_pre_push_lock_wait(self) -> None:
        with (
            patch("teatree.cli.verify_gates._prek_available", return_value=True),
            patch("teatree.cli.verify_gates._timeout_available", return_value=True),
            patch("teatree.cli.verify_gates.changed_paths", return_value=_changed("README.md")),
            patch(
                "teatree.core.admission.machine_load.read_load_and_cores",
                side_effect=[(0.0, 8), (16.0, 8), (0.0, 8)],
            ),
            patch("teatree.cli.verify_gates.run_streamed", side_effect=[0, 124, 0]) as run,
        ):
            result = runner.invoke(app, ["tool", "verify-gates"])

        assert result.exit_code == 1
        commands = _calls(run)
        assert [command[3] for command in commands] == ["600s", "2700s", "600s"]
        assert run.call_args_list[1].kwargs["env"]["T3_PUSH_GATE_LOCK_WAIT_SECONDS"] == "1500"
        assert "load 16.0/8" in result.output
        assert "2700s" in result.output
        assert "pre-push (CI-parity gates) (load 16.0/8, deadline 2700s, lock wait 1500s)" in result.output

    def test_a_timed_out_commit_stage_reports_no_lock_wait(self) -> None:
        with (
            patch("teatree.cli.verify_gates._prek_available", return_value=True),
            patch("teatree.cli.verify_gates._timeout_available", return_value=True),
            patch("teatree.cli.verify_gates.changed_paths", return_value=_changed("README.md")),
            patch("teatree.core.admission.machine_load.read_load_and_cores", return_value=(0.0, 8)),
            patch("teatree.cli.verify_gates.run_streamed", side_effect=[124, 0, 0]),
        ):
            result = runner.invoke(app, ["tool", "verify-gates"])

        assert result.exit_code == 1
        assert "commit (load 0.0/8, deadline 600s, lock wait 0s)" in result.output

    def test_load_multiplier_stops_at_three(self) -> None:
        with (
            patch("teatree.cli.verify_gates._prek_available", return_value=True),
            patch("teatree.cli.verify_gates._timeout_available", return_value=True),
            patch("teatree.cli.verify_gates.changed_paths", return_value=_changed("README.md")),
            patch("teatree.core.admission.machine_load.read_load_and_cores", return_value=(80.0, 8)),
            patch("teatree.cli.verify_gates.run_streamed", return_value=0) as run,
        ):
            result = runner.invoke(app, ["tool", "verify-gates"])

        assert result.exit_code == 0
        assert [command[3] for command in _calls(run)] == ["1800s", "3300s", "1800s"]

    def test_missing_timeout_fails_closed(self) -> None:
        with (
            patch("teatree.cli.verify_gates._prek_available", return_value=True),
            patch("teatree.cli.verify_gates._timeout_available", return_value=False),
            patch("teatree.cli.verify_gates.run_streamed") as run,
        ):
            result = runner.invoke(app, ["tool", "verify-gates"])
        assert result.exit_code == 1
        run.assert_not_called()

    def test_uses_canonical_pre_push_stage_value(self) -> None:
        """Prek rejects the literal ``push``; the canonical value is ``pre-push``."""
        with (
            patch("teatree.cli.verify_gates._prek_available", return_value=True),
            patch("teatree.cli.verify_gates.run_streamed", return_value=0) as run,
        ):
            runner.invoke(app, ["tool", "verify-gates"])
        push = [c for c in _calls(run) if "--hook-stage" in c]
        assert push, "verify-gates must invoke the push stage"
        assert "push" not in push[0], "must pass pre-push, not the rejected 'push'"

    @pytest.mark.parametrize("failing_stage", ["commit", "pre-push", "manual"])
    def test_fails_when_any_stage_fails(
        self, worktree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing_stage: str
    ) -> None:
        _write_prek_config(worktree, *(_manual_hook(hook) for hook in CI_JOB_MANUAL_HOOKS))
        monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))

        def _rc(cmd: list[str], **_kwargs: object) -> int:
            stage = cmd[-1] if "--hook-stage" in cmd else "commit"
            return 1 if stage == failing_stage else 0

        with (
            patch("teatree.cli.verify_gates._prek_available", return_value=True),
            patch("teatree.cli.verify_gates.run_streamed", side_effect=_rc),
        ):
            result = runner.invoke(app, ["tool", "verify-gates"])
        assert result.exit_code == 1
        assert f"FAILED stage(s): {failing_stage}" in _text(result)
        assert not list(tmp_path.glob("t3-verify-gates-*"))

    def test_sigterm_during_a_stage_removes_the_private_root(
        self, worktree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _write_prek_config(worktree, *(_manual_hook(hook) for hook in CI_JOB_MANUAL_HOOKS))
        monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))

        def _terminated(cmd: list[str], **_kwargs: object) -> int:
            os.kill(os.getpid(), signal.SIGTERM)
            return 0

        with (
            patch("teatree.cli.verify_gates._prek_available", return_value=True),
            patch("teatree.cli.verify_gates.run_streamed", side_effect=_terminated),
        ):
            runner.invoke(app, ["tool", "verify-gates"])

        assert not list(tmp_path.glob("t3-verify-gates-*"))

    def test_both_green_passes(self, worktree: Path) -> None:
        with (
            patch("teatree.cli.verify_gates._prek_available", return_value=True),
            patch("teatree.cli.verify_gates.run_streamed", return_value=0),
            patch("teatree.cli.verify_gates.write_gate_receipt") as receipt,
        ):
            result = runner.invoke(app, ["tool", "verify-gates"])
        assert result.exit_code == 0
        assert receipt.call_args_list[0].kwargs["state"] == "incomplete"
        assert receipt.call_args_list[-1].kwargs["state"] == "green"

    @pytest.mark.parametrize(
        ("locked", "uvx_serves", "exit_code", "prek_argv"),
        [
            ("0.5.7", True, 0, ["prek"]),
            ("0.4.0", True, 0, ["uvx", "--from", "prek==0.4.0", "prek"]),
            ("0.4.0", False, 1, None),
            ("malformed", True, 1, None),
            ("ambiguous", True, 1, None),
            ("unpinned", True, 0, ["prek"]),
        ],
    )
    def test_grades_with_the_hook_version_the_measured_checkout_pins(
        self,
        worktree: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        locked: str,
        *,
        uvx_serves: bool,
        exit_code: int,
        prek_argv: list[str] | None,
    ) -> None:
        lock = worktree / "uv.lock"
        package = '[[package]]\nname = "prek"\nversion = "{}"\n'
        contents = {
            "malformed": "[invalid",
            "ambiguous": package.format("0.4.0") + package.format("0.5.7"),
            "unpinned": '[[package]]\nname = "some-tool"\nversion = "1"\n',
        }
        lock.write_text(contents.get(locked, package.format(locked)))
        for name, script in (
            ("prek", "print('prek 0.5.7')"),
            ("uvx", f"import sys; print('prek ' + sys.argv[2].split('==')[1]) if {uvx_serves} else sys.exit(1)"),
        ):
            shim = tmp_path / name
            shim.write_text(f"#!{sys.executable}\n{script}\n")
            shim.chmod(0o755)
        monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
        nested = worktree / "component"
        nested.mkdir()
        monkeypatch.chdir(tmp_path)
        with (
            patch("teatree.cli.verify_gates.run_streamed", return_value=0) as stages,
            patch("teatree.cli.verify_gates.write_gate_receipt") as receipt,
        ):
            result = runner.invoke(app, ["tool", "verify-gates", "--repo", str(nested)])
        assert result.exit_code == exit_code, result.output
        launched = [call.args[0][4 : 4 + len(prek_argv or [])] for call in stages.call_args_list]
        assert launched == ([prek_argv] * 3 if prek_argv else [])
        assert (
            (f"grading with `{' '.join(prek_argv)}`" in result.output)
            if prek_argv
            else "grading with" not in result.output
        )
        if exit_code:
            reason = receipt.call_args.kwargs["reason"]
            assert receipt.call_args.kwargs["state"] == "incomplete"
            assert "uv.lock" in result.output
            assert "uv.lock" in reason
            if locked == "0.4.0":
                assert all(version in reason for version in (locked, "0.5.7"))

    def test_missing_prek_fails_closed(self, worktree: Path) -> None:
        with patch("teatree.cli.verify_gates._prek_available", return_value=False):
            result = runner.invoke(app, ["tool", "verify-gates"])
        assert result.exit_code == 1


class TestPrekConfig:
    """The config prek itself loads: the nearest one at or above the run directory, within the checkout."""

    def test_no_config_is_none(self, tmp_path: Path) -> None:
        assert _prek_config(tmp_path, tmp_path) is None

    def test_subdirectory_without_its_own_config_reads_the_toplevel_one(self, tmp_path: Path) -> None:
        _write_prek_config(tmp_path)
        (tmp_path / "docs").mkdir()
        assert _prek_config(tmp_path / "docs", tmp_path) == tmp_path / ".pre-commit-config.yaml"

    def test_nearest_config_wins_over_the_toplevel_one(self, tmp_path: Path) -> None:
        _write_prek_config(tmp_path)
        (tmp_path / "docs").mkdir()
        _write_prek_config(tmp_path / "docs")
        assert _prek_config(tmp_path / "docs", tmp_path) == tmp_path / "docs" / ".pre-commit-config.yaml"

    def test_never_reads_above_the_checkout(self, tmp_path: Path) -> None:
        _write_prek_config(tmp_path)
        (tmp_path / "checkout").mkdir()
        assert _prek_config(tmp_path / "checkout", tmp_path / "checkout") is None

    @pytest.mark.parametrize(
        ("present", "loaded"),
        [
            (("prek.toml", ".pre-commit-config.yaml", ".pre-commit-config.yml"), "prek.toml"),
            ((".pre-commit-config.yaml", ".pre-commit-config.yml"), ".pre-commit-config.yaml"),
            ((".pre-commit-config.yml",), ".pre-commit-config.yml"),
        ],
        ids=["toml-first", "yaml-before-yml", "yml-alone"],
    )
    def test_follows_preks_file_precedence(self, tmp_path: Path, present: tuple[str, ...], loaded: str) -> None:
        for name in present:
            (tmp_path / name).write_text("", encoding="utf-8")
        assert _prek_config(tmp_path, tmp_path) == tmp_path / loaded


class TestDeclaredManualHooks:
    """Which CI-job hooks a prek config runs at the manual stage."""

    @pytest.mark.parametrize(
        "raw",
        [
            b"repos: [\n",
            b"\xff\xfe\x00",
            b"",
            b"- a list\n",
            b"repos: 3\n",
            b"repos: [3]\n",
            b"repos: [{hooks: [{}]}]\n",
        ],
        ids=["yaml-error", "not-utf8", "empty", "top-level-list", "repos-not-list", "repo-not-mapping", "hook-no-id"],
    )
    def test_unparsable_yaml_config_selects_every_hook(self, tmp_path: Path, raw: bytes) -> None:
        config = tmp_path / ".pre-commit-config.yaml"
        config.write_bytes(raw)
        assert _declared_manual_hooks(config) == CI_JOB_MANUAL_HOOKS

    @pytest.mark.parametrize("lookup_error", [False, True], ids=["invalid-calendar-date", "config-lookup-error"])
    def test_unreadable_config_keeps_all_manual_checks(self, tmp_path: Path, *, lookup_error: bool) -> None:
        child = tmp_path / "subdir"
        child.mkdir()
        (tmp_path / ".pre-commit-config.yaml").write_text("repos: []\n")
        if lookup_error:
            (child / "prek.toml").symlink_to("prek.toml")
        else:
            (child / ".pre-commit-config.yaml").write_text("repos: []\nlabel: 2026-02-31\n")

        stages, _ = _stage_commands(["--all-files"], child, tmp_path, ["prek"])

        assert set(CI_JOB_MANUAL_HOOKS) <= set(dict(stages)["manual (CI-job hooks)"])

    def test_unparsable_toml_config_selects_every_hook(self, tmp_path: Path) -> None:
        config = tmp_path / "prek.toml"
        config.write_text("[[repos]\n", encoding="utf-8")
        assert _declared_manual_hooks(config) == CI_JOB_MANUAL_HOOKS

    def test_unreadable_config_selects_every_hook(self, tmp_path: Path) -> None:
        assert _declared_manual_hooks(tmp_path / ".pre-commit-config.yaml") == CI_JOB_MANUAL_HOOKS

    def test_neither_hook_declared_selects_none(self, tmp_path: Path) -> None:
        _write_prek_config(tmp_path, _hook("ruff"))
        assert _declared_manual_hooks(tmp_path / ".pre-commit-config.yaml") == ()

    def test_config_with_no_repos_entries_selects_none(self, tmp_path: Path) -> None:
        config = tmp_path / ".pre-commit-config.yaml"
        config.write_text("repos: []\n", encoding="utf-8")
        assert _declared_manual_hooks(config) == ()

    def test_hook_stages_decide(self, tmp_path: Path) -> None:
        _write_prek_config(
            tmp_path,
            _hook("test-path-mirror", stages=["manual"]),
            _hook("test-shape", stages=["pre-commit"]),
            default_stages=["manual"],
        )
        assert _declared_manual_hooks(tmp_path / ".pre-commit-config.yaml") == ("test-path-mirror",)

    def test_hook_without_stages_takes_the_default_stages(self, tmp_path: Path) -> None:
        _write_prek_config(tmp_path, _hook("test-path-mirror"), _hook("test-shape"), default_stages=["pre-commit"])
        assert _declared_manual_hooks(tmp_path / ".pre-commit-config.yaml") == ()

    def test_hook_without_any_stages_runs_at_every_stage(self, tmp_path: Path) -> None:
        _write_prek_config(tmp_path, _hook("test-shape"))
        assert _declared_manual_hooks(tmp_path / ".pre-commit-config.yaml") == ("test-shape",)

    def test_prek_toml_stages_decide(self, tmp_path: Path) -> None:
        _write_prek_toml(tmp_path, _manual_hook("test-shape"), _hook("test-path-mirror", stages=["pre-commit"]))
        assert _declared_manual_hooks(tmp_path / "prek.toml") == ("test-shape",)


@pytest.mark.usefixtures("_healthy_resource_preflight")
class TestVerifyGatesDisclosesTheTree:
    def test_new_head_committed_during_gates_cannot_get_green_receipt(self, worktree: Path) -> None:
        starting_head = _head_sha(worktree)

        def _run(cmd: list[str], **_kwargs: object) -> int:
            if "--hook-stage" not in cmd:
                run_git(worktree, "commit", "-q", "--allow-empty", "-m", "concurrent commit")
            return 0

        with (
            patch("teatree.cli.verify_gates._prek_available", return_value=True),
            patch("teatree.cli.verify_gates.run_streamed", side_effect=_run),
            patch("teatree.cli.verify_gates.write_gate_receipt") as receipt,
        ):
            result = runner.invoke(app, ["tool", "verify-gates"])

        assert _head_sha(worktree) != starting_head
        assert result.exit_code == 2
        assert "checkout changed" in _text(result)
        assert receipt.call_args_list[-1].kwargs["state"] == "incomplete"

    def test_green_summary_names_the_measured_head_sha(self, worktree: Path) -> None:
        with (
            patch("teatree.cli.verify_gates._prek_available", return_value=True),
            patch("teatree.cli.verify_gates.run_streamed", return_value=0),
        ):
            result = runner.invoke(app, ["tool", "verify-gates"])
        assert result.exit_code == 0
        assert _head_sha(worktree) in _text(result)

    def test_failed_summary_names_the_measured_head_sha(self, worktree: Path) -> None:
        with (
            patch("teatree.cli.verify_gates._prek_available", return_value=True),
            patch("teatree.cli.verify_gates.run_streamed", return_value=1),
        ):
            result = runner.invoke(app, ["tool", "verify-gates"])
        assert result.exit_code == 1
        assert _head_sha(worktree) in _text(result)

    def test_banner_names_the_branch_and_venue(self, worktree: Path) -> None:
        with (
            patch("teatree.cli.verify_gates._prek_available", return_value=True),
            patch("teatree.cli.verify_gates.run_streamed", return_value=0),
        ):
            result = runner.invoke(app, ["tool", "verify-gates"])
        text = _text(result)
        assert "feature" in text
        assert "worktree" in text

    def test_green_run_names_the_ci_jobs_it_does_not_cover(self, worktree: Path) -> None:
        with (
            patch("teatree.cli.verify_gates._prek_available", return_value=True),
            patch("teatree.cli.verify_gates.run_streamed", return_value=0),
        ):
            result = runner.invoke(app, ["tool", "verify-gates"])
        text = _text(result)
        for job in UNCOVERED_CI_JOBS:
            assert job in text, f"the uncovered-surfaces line must name {job}"


@pytest.mark.usefixtures("_healthy_resource_preflight")
class TestVerifyGatesRefusesTheWrongTree:
    def test_clean_main_clone_on_default_branch_is_refused(self, main_clone: Path) -> None:
        with (
            patch("teatree.cli.verify_gates._prek_available", return_value=True),
            patch("teatree.cli.verify_gates.run_streamed", return_value=0) as run,
            patch("teatree.cli.verify_gates.write_gate_receipt") as receipt,
        ):
            result = runner.invoke(app, ["tool", "verify-gates"])
        assert result.exit_code == 2
        assert not _calls(run), "a refused tree must not be graded"
        receipt.assert_not_called()
        assert "--allow-main-clone" in _text(result)

    def test_allow_main_clone_grades_it_anyway(self, main_clone: Path) -> None:
        with (
            patch("teatree.cli.verify_gates._prek_available", return_value=True),
            patch("teatree.cli.verify_gates.run_streamed", return_value=0) as run,
        ):
            result = runner.invoke(app, ["tool", "verify-gates", "--allow-main-clone"])
        assert result.exit_code == 0
        assert _calls(run), "the explicit override must still run the gates"

    def test_dirty_main_clone_runs_because_it_carries_a_change(self, main_clone: Path) -> None:
        (main_clone / "scratch.txt").write_text("work in progress\n", encoding="utf-8")
        run_git(main_clone, "add", "scratch.txt")
        with (
            patch("teatree.cli.verify_gates._prek_available", return_value=True),
            patch("teatree.cli.verify_gates.run_streamed", return_value=0) as run,
        ):
            result = runner.invoke(app, ["tool", "verify-gates"])
        assert result.exit_code == 0
        assert _calls(run)

    def test_detached_head_is_never_the_default_branch(self, main_clone: Path) -> None:
        run_git(main_clone, "checkout", "--detach")
        with (
            patch("teatree.cli.verify_gates._prek_available", return_value=True),
            patch("teatree.cli.verify_gates.run_streamed", return_value=0) as run,
        ):
            result = runner.invoke(app, ["tool", "verify-gates"])
        assert result.exit_code == 0
        assert _calls(run), "a cold-review detached checkout is a real target"

    def test_untracked_scratch_does_not_excuse_a_clean_main_clone(self, main_clone: Path) -> None:
        """``--all-files`` grades TRACKED files, so an unadded scratch file measured nothing extra."""
        (main_clone / "scratch.txt").write_text("notes\n", encoding="utf-8")
        with (
            patch("teatree.cli.verify_gates._prek_available", return_value=True),
            patch("teatree.cli.verify_gates.run_streamed", return_value=0) as run,
        ):
            result = runner.invoke(app, ["tool", "verify-gates"])
        assert result.exit_code == 2
        assert not _calls(run)

    def test_configured_target_branch_is_refused_like_the_default(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A fork's ``teatree.targetBranch`` checkout is the same structural non-target."""
        clone = make_git_repo(tmp_path / "fork", default_branch="development")
        run_git(clone, "config", "teatree.targetBranch", "development")
        monkeypatch.chdir(clone)
        with (
            patch("teatree.cli.verify_gates._prek_available", return_value=True),
            patch("teatree.cli.verify_gates.run_streamed", return_value=0) as run,
        ):
            result = runner.invoke(app, ["tool", "verify-gates"])
        assert result.exit_code == 2
        assert not _calls(run)

    def test_non_git_directory_is_refused_before_any_hook(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        plain = tmp_path / "plain"
        plain.mkdir()
        monkeypatch.chdir(plain)
        with (
            patch("teatree.cli.verify_gates._prek_available", return_value=True),
            patch("teatree.cli.verify_gates.run_streamed", return_value=0) as run,
        ):
            result = runner.invoke(app, ["tool", "verify-gates"])
        assert result.exit_code == 2
        assert not _calls(run)


@pytest.mark.usefixtures("_healthy_resource_preflight")
class TestVerifyGatesExpectSha:
    def test_mismatched_target_is_refused_before_any_hook(self, worktree: Path) -> None:
        with (
            patch("teatree.cli.verify_gates._prek_available", return_value=True),
            patch("teatree.cli.verify_gates.run_streamed", return_value=0) as run,
        ):
            result = runner.invoke(app, ["tool", "verify-gates", "--expect-sha", "0" * 40])
        assert result.exit_code == 2
        assert not _calls(run), "the wrong tree must not be graded"
        assert _head_sha(worktree) in _text(result)

    def test_matching_full_sha_runs_every_stage(self, worktree: Path) -> None:
        _write_prek_config(worktree, *(_manual_hook(hook) for hook in CI_JOB_MANUAL_HOOKS))
        with (
            patch("teatree.cli.verify_gates._prek_available", return_value=True),
            patch("teatree.cli.verify_gates.run_streamed", return_value=0) as run,
        ):
            result = runner.invoke(app, ["tool", "verify-gates", "--expect-sha", _head_sha(worktree)])
        assert result.exit_code == 0
        assert len(_calls(run)) == 3

    def test_matching_abbreviated_sha_runs(self, worktree: Path) -> None:
        with (
            patch("teatree.cli.verify_gates._prek_available", return_value=True),
            patch("teatree.cli.verify_gates.run_streamed", return_value=0),
        ):
            result = runner.invoke(app, ["tool", "verify-gates", "--expect-sha", _head_sha(worktree)[:12]])
        assert result.exit_code == 0

    def test_uppercase_sha_from_a_forge_ui_still_matches(self, worktree: Path) -> None:
        with (
            patch("teatree.cli.verify_gates._prek_available", return_value=True),
            patch("teatree.cli.verify_gates.run_streamed", return_value=0),
        ):
            result = runner.invoke(app, ["tool", "verify-gates", "--expect-sha", _head_sha(worktree).upper()])
        assert result.exit_code == 0

    def test_explicit_target_overrides_the_main_clone_refusal(self, main_clone: Path) -> None:
        """Naming the sha IS saying which tree you meant — the refusal has nothing to add."""
        before = (
            run_git(main_clone, "rev-parse", "HEAD"),
            run_git(main_clone, "symbolic-ref", "--short", "HEAD"),
            (main_clone / ".git" / "logs" / "HEAD").read_bytes(),
        )
        with (
            patch("teatree.cli.verify_gates._prek_available", return_value=True),
            patch("teatree.cli.verify_gates.run_streamed", return_value=0) as run,
        ):
            result = runner.invoke(app, ["tool", "verify-gates", "--expect-sha", _head_sha(main_clone)])
        assert result.exit_code == 0
        assert _calls(run)
        assert before == (
            run_git(main_clone, "rev-parse", "HEAD"),
            run_git(main_clone, "symbolic-ref", "--short", "HEAD"),
            (main_clone / ".git" / "logs" / "HEAD").read_bytes(),
        )

    def test_env_var_supplies_the_target(self, worktree: Path) -> None:
        with (
            patch("teatree.cli.verify_gates._prek_available", return_value=True),
            patch("teatree.cli.verify_gates.run_streamed", return_value=0) as run,
        ):
            result = runner.invoke(
                app,
                ["tool", "verify-gates"],
                env={"T3_VERIFY_GATES_EXPECT_SHA": "0" * 40},
            )
        assert result.exit_code == 2
        assert not _calls(run)

    def test_empty_env_var_is_not_a_target(self, worktree: Path) -> None:
        with (
            patch("teatree.cli.verify_gates._prek_available", return_value=True),
            patch("teatree.cli.verify_gates.run_streamed", return_value=0) as run,
        ):
            result = runner.invoke(app, ["tool", "verify-gates"], env={"T3_VERIFY_GATES_EXPECT_SHA": ""})
        assert result.exit_code == 0
        assert _calls(run)


class TestVerifyGatesFollowsTheInvocationCwd:
    """The containerized process cwd is the container WORKDIR, not the operator's.

    Measuring/grading ``Path.cwd()`` graded whatever checkout happened to be mounted at
    WORKDIR (or refused a non-git WORKDIR) instead of the ticket worktree declared via
    ``FACTORY_INVOCATION_CWD``.
    """

    @pytest.fixture(autouse=True)
    def _healthy_gate_host(self) -> Iterator[None]:
        with (
            patch("teatree.cli.verify_gates._prek_available", return_value=True),
            patch("teatree.cli.verify_gates._timeout_available", return_value=True),
            patch("teatree.cli.verify_gates._resource_refusal", return_value=""),
        ):
            yield

    def test_declared_invocation_cwd_is_measured_not_the_process_cwd(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        declared = _make_feature_worktree(tmp_path, "declared")
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        monkeypatch.setenv("FACTORY_INVOCATION_CWD", str(declared))
        monkeypatch.chdir(elsewhere)

        with (
            patch("teatree.cli.verify_gates.run_streamed", return_value=0),
            patch("teatree.cli.verify_gates.write_gate_receipt") as receipt,
        ):
            result = runner.invoke(app, ["tool", "verify-gates"])

        assert result.exit_code == 0, _text(result)
        assert _head_sha(declared) in _text(result)
        assert receipt.call_args_list[-1].args[0] == declared

    def test_prek_subprocess_runs_with_cwd_the_declared_worktree(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        declared = _make_feature_worktree(tmp_path, "declared")
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        monkeypatch.setenv("FACTORY_INVOCATION_CWD", str(declared))
        monkeypatch.chdir(elsewhere)

        with patch("teatree.cli.verify_gates.run_streamed", return_value=0) as run:
            result = runner.invoke(app, ["tool", "verify-gates"])

        assert result.exit_code == 0, _text(result)
        assert run.call_args_list, "prek must have been invoked"
        assert all(call.kwargs.get("cwd") == declared for call in run.call_args_list)

    def test_an_explicit_repo_still_wins_over_the_declared_cwd(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Control: the declaration is a DEFAULT, never an override of what the caller asked."""
        declared = _make_feature_worktree(tmp_path, "declared")
        explicit = _make_feature_worktree(tmp_path, "explicit")
        monkeypatch.setenv("FACTORY_INVOCATION_CWD", str(declared))

        with patch("teatree.cli.verify_gates.run_streamed", return_value=0):
            result = runner.invoke(app, ["tool", "verify-gates", "--repo", str(explicit)])

        assert result.exit_code == 0, _text(result)
        assert _head_sha(explicit) in _text(result)

    def test_no_declaration_falls_back_to_the_process_cwd(
        self, worktree: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Control: a host-native run is byte-identical to the earlier behaviour."""
        monkeypatch.delenv("FACTORY_INVOCATION_CWD", raising=False)

        with patch("teatree.cli.verify_gates.run_streamed", return_value=0):
            result = runner.invoke(app, ["tool", "verify-gates"])

        assert result.exit_code == 0, _text(result)
        assert _head_sha(worktree) in _text(result)


def test_every_cheap_gate_is_a_hook_the_root_config_declares() -> None:
    config = yaml.safe_load((Path(__file__).resolve().parents[2] / ".pre-commit-config.yaml").read_text())
    declared = {hook["id"] for entry in config["repos"] for hook in entry.get("hooks") or []}

    assert set(CHEAP_GATE_HOOKS) <= declared
