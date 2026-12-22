"""Tests for ``e2e in-tree`` — the runner that runs THIS checkout's Playwright config.

The third source beside ``project`` (the repo's own pytest suite) and ``external``
(a cloned specs repo). What separates it is the absence of every precondition the
other two carry: no specs clone, no frontend port, no env cache, no credentials —
so a browserless CI lane reproduces locally byte-for-byte.
"""

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Iterator
from io import StringIO
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command

import teatree.core.management.commands._e2e_in_tree as in_tree_mod
import teatree.utils.run as utils_run_mod
from teatree.core.management.commands._e2e_run_result import BrowserRunExit
from teatree.core.modelkit.e2e_lane import E2eLane
from tests._overlay_hooks import StubOverlay
from tests._uv_stub import executable
from tests.teatree_core.management_commands._overlays import (
    _PLAYWRIGHT_ARGS_OVERLAY,
    FULL_OVERLAY,
    FullE2E,
    _patch_overlays,
)

pytestmark = pytest.mark.filterwarnings(
    "ignore:In Typer, only the parameter 'autocompletion' is supported.*:DeprecationWarning",
)

_GIT = shutil.which("git") or "git"


def _popen_returning(returncode: int) -> MagicMock:
    """A ``Popen`` double: records the call, yields a proc that exits *returncode*."""
    proc = MagicMock()
    proc.stdout = iter(["Running 1 test using 1 worker\n", "  1 passed (1.0s)\n"])
    proc.stderr = iter(())
    ctx = MagicMock()
    ctx.__enter__.return_value = proc
    ctx.__exit__.return_value = False
    process = MagicMock(return_value=ctx)

    def finish() -> int:
        env = process.call_args.kwargs["env"]
        Path(env["T3_PLAYWRIGHT_COUNTS_FILE"]).write_text(
            json.dumps({"failed" if returncode else "passed": 1}), encoding="utf-8"
        )
        return returncode

    proc.wait.side_effect = finish
    return process


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    root = tmp_path / "widget-app"
    (root / "e2e" / "api").mkdir(parents=True)
    subprocess.run([_GIT, "init", "-q", "-b", "main"], cwd=root, check=True, capture_output=True)
    return root


@pytest.fixture
def _at_checkout(checkout: Path) -> Iterator[None]:
    with patch.dict(os.environ, {"FACTORY_INVOCATION_CWD": str(checkout)}):
        yield


@pytest.fixture
def popen() -> Iterator[MagicMock]:
    mock = _popen_returning(0)
    with patch.object(utils_run_mod, "Popen", mock):
        yield mock


def _invocation(popen: MagicMock) -> tuple[list[str], str, dict[str, str] | None]:
    args, kwargs = popen.call_args
    return list(args[0]), kwargs["cwd"], kwargs["env"]


@pytest.mark.usefixtures("_at_checkout")
class TestRunsTheCheckoutsOwnLane:
    def test_overlay_resolves_the_config_and_the_e2e_dir_is_the_cwd(self, checkout: Path, popen: MagicMock) -> None:
        with _patch_overlays(_PLAYWRIGHT_ARGS_OVERLAY):
            call_command("e2e", "in-tree", test_path="e2e/api/checkout.spec.ts")

        cmd, cwd, _env = _invocation(popen)
        assert cmd == ["npx", "playwright", "test", "-c", "api.config.ts", "api/checkout.spec.ts"]
        assert Path(cwd) == checkout / "e2e"

    def test_registered_config_and_spec_resolve_from_the_nested_suite(self, checkout: Path, popen: MagicMock) -> None:
        spec = "e2e/api/checkout.spec.ts"
        lane = E2eLane(targets=frozenset({"qa"}), suite_dir="api", playwright_args=("-c", "nested.ts"))
        with (
            _patch_overlays(FULL_OVERLAY),
            patch.object(FullE2E, "spec_paths", return_value=(spec,)),
            patch.object(FullE2E, "run_provenance", return_value="checkout"),
            patch.object(FullE2E, "e2e_lanes", return_value={"checkout": lane}),
        ):
            call_command("e2e", "in-tree", test_path=spec)

        cmd, cwd, _env = _invocation(popen)
        assert Path(cwd) == checkout / "e2e" / "api"
        assert cmd == ["npx", "playwright", "test", "-c", "nested.ts", "checkout.spec.ts"]

    @pytest.mark.parametrize(
        "filter_path", ["{root}/e2e/api/checkout.spec.ts", "api/checkout.spec.ts", "checkout.spec.ts:42"]
    )
    def test_filter_forms_resolve_the_registered_path_before_overriding_the_config(
        self, checkout: Path, popen: MagicMock, filter_path: str
    ) -> None:
        spec = "e2e/api/checkout.spec.ts"
        lane = E2eLane(targets=frozenset({"qa"}), suite_dir="api", playwright_args=("-c", "nested.ts"))
        with (
            _patch_overlays(FULL_OVERLAY),
            patch.object(FullE2E, "spec_paths", return_value=(spec,)),
            patch.object(FullE2E, "run_provenance", side_effect={spec: "checkout"}.get),
            patch.object(FullE2E, "e2e_lanes", return_value={"checkout": lane}),
        ):
            call_command("e2e", "in-tree", test_path=filter_path.format(root=checkout), config="override.ts")

        cmd, cwd, _env = _invocation(popen)
        assert Path(cwd) == checkout / "e2e" / "api"
        expected = "checkout.spec.ts:42" if filter_path.endswith(":42") else "checkout.spec.ts"
        assert cmd == ["npx", "playwright", "test", "-c", "override.ts", expected]

    def test_a_whole_lane_directory_is_a_valid_filter(self, popen: MagicMock) -> None:
        with _patch_overlays(_PLAYWRIGHT_ARGS_OVERLAY):
            call_command("e2e", "in-tree", test_path="e2e/api/")

        assert _invocation(popen)[0][-1] == "api/"

    @pytest.mark.parametrize("filter_path", ["e2e/api/", "api", "{root}/e2e/api"])
    def test_a_registered_directory_uses_the_explicit_config_from_the_suite_root(
        self, checkout: Path, popen: MagicMock, filter_path: str
    ) -> None:
        spec = "e2e/api/checkout.spec.ts"
        lane = E2eLane(targets=frozenset({"qa"}), suite_dir="api", playwright_args=("-c", "nested.ts"))
        with (
            _patch_overlays(FULL_OVERLAY),
            patch.object(FullE2E, "spec_paths", return_value=(spec,)),
            patch.object(FullE2E, "run_provenance", side_effect={spec: "checkout"}.get),
            patch.object(FullE2E, "e2e_lanes", return_value={"checkout": lane}),
        ):
            call_command("e2e", "in-tree", test_path=filter_path.format(root=checkout), config="directory.ts")

        cmd, cwd, _env = _invocation(popen)
        assert Path(cwd) == checkout / "e2e"
        assert cmd[:-1] == ["npx", "playwright", "test", "-c", "directory.ts"]
        assert cmd[-1].rstrip("/") == "api"

    def test_a_registered_filter_takes_precedence_over_a_directory_with_the_same_name(
        self, checkout: Path, popen: MagicMock
    ) -> None:
        spec = "e2e/api/checkout.spec.ts"
        (checkout / "e2e" / "checkout.spec.ts").mkdir()
        lane = E2eLane(targets=frozenset({"qa"}), suite_dir="api", playwright_args=("-c", "nested.ts"))
        with (
            _patch_overlays(FULL_OVERLAY),
            patch.object(FullE2E, "spec_paths", return_value=(spec,)),
            patch.object(FullE2E, "run_provenance", side_effect={spec: "checkout"}.get),
            patch.object(FullE2E, "e2e_lanes", return_value={"checkout": lane}),
        ):
            call_command("e2e", "in-tree", test_path="checkout.spec.ts", config="override.ts")

        cmd, cwd, _env = _invocation(popen)
        assert Path(cwd) == checkout / "e2e" / "api"
        assert cmd == ["npx", "playwright", "test", "-c", "override.ts", "checkout.spec.ts"]

    def test_an_explicit_directory_filter_refuses_an_unreadable_registry(self, popen: MagicMock) -> None:
        stderr = StringIO()
        with (
            _patch_overlays(FULL_OVERLAY),
            patch.object(FullE2E, "spec_paths", side_effect=OSError("registry unavailable")),
            pytest.raises(SystemExit) as exc,
        ):
            call_command("e2e", "in-tree", test_path="api", config="directory.ts", stderr=stderr)

        assert exc.value.code == 2
        assert "could not resolve the registered E2E paths (registry unavailable)" in stderr.getvalue()
        popen.assert_not_called()

    def test_a_path_already_relative_to_the_e2e_dir_is_passed_through(self, popen: MagicMock) -> None:
        with _patch_overlays(_PLAYWRIGHT_ARGS_OVERLAY):
            call_command("e2e", "in-tree", test_path="api/checkout.spec.ts")

        assert _invocation(popen)[0][-1] == "api/checkout.spec.ts"

    def test_explicit_config_overrides_the_overlay_mapping(self, popen: MagicMock) -> None:
        with _patch_overlays(_PLAYWRIGHT_ARGS_OVERLAY):
            call_command("e2e", "in-tree", test_path="e2e/api", config="unit.config.ts")

        assert _invocation(popen)[0] == ["npx", "playwright", "test", "-c", "unit.config.ts", "api"]

    def test_a_config_alone_runs_the_whole_lane(self, popen: MagicMock) -> None:
        with _patch_overlays(_PLAYWRIGHT_ARGS_OVERLAY):
            call_command("e2e", "in-tree", config="unit.config.ts")

        assert _invocation(popen)[0] == ["npx", "playwright", "test", "-c", "unit.config.ts"]

    def test_a_config_alone_runs_with_registered_specs(self, popen: MagicMock) -> None:
        with (
            _patch_overlays(FULL_OVERLAY),
            patch.object(FullE2E, "spec_paths", return_value=("e2e/api/checkout.spec.ts",)),
        ):
            call_command("e2e", "in-tree", config="unit.config.ts")

        assert _invocation(popen)[0] == ["npx", "playwright", "test", "-c", "unit.config.ts"]

    def test_nothing_about_a_stack_or_a_tenant_reaches_the_run(self, popen: MagicMock) -> None:
        with _patch_overlays(_PLAYWRIGHT_ARGS_OVERLAY):
            call_command("e2e", "in-tree", test_path="e2e/api/")

            env = dict(_invocation(popen)[2] or {})
            assert env.pop("PW_TEST_REPORTER").endswith("playwright_counts.cjs")
            assert env.pop("T3_PLAYWRIGHT_COUNTS_FILE").endswith("counts.json")
            assert env == dict(os.environ)

    def test_a_failing_lane_exits_with_playwrights_code(self) -> None:
        with (
            patch.object(utils_run_mod, "Popen", _popen_returning(3)),
            _patch_overlays(_PLAYWRIGHT_ARGS_OVERLAY),
            pytest.raises(SystemExit) as exc,
        ):
            call_command("e2e", "in-tree", test_path="e2e/api/")

        assert exc.value.code == 3


@pytest.mark.parametrize(
    ("counts", "status", "reason"),
    [
        ({"skipped": 2}, 0, "2 skipped"),
        ({"failed": 1, "did not run": 1}, 7, "1 did not run"),
        ({"passed": 1, "did not run": 1}, 0, "1 did not run"),
        (None, 0, "unverified"),
    ],
)
@pytest.mark.usefixtures("_at_checkout")
def test_a_browser_run_without_complete_results_cannot_pass(
    checkout: Path,
    monkeypatch: pytest.MonkeyPatch,
    counts: dict[str, int] | None,
    status: int,
    reason: str,
) -> None:
    bin_dir = checkout / "bin"
    executable(
        bin_dir / "npx",
        f"#!{sys.executable}\n"
        "import os, pathlib\n"
        f"if {counts is not None!r}:\n"
        f"    pathlib.Path(os.environ['T3_PLAYWRIGHT_COUNTS_FILE']).write_text({json.dumps(counts)!r})\n"
        f"raise SystemExit({status})\n",
    )
    monkeypatch.setenv("PATH", str(bin_dir), prepend=os.pathsep)
    stderr = StringIO()
    with _patch_overlays(_PLAYWRIGHT_ARGS_OVERLAY), pytest.raises(SystemExit) as failure:
        call_command("e2e", "in-tree", config="unit.config.ts", stderr=stderr)
    assert failure.value.code == (status or 1)
    error = stderr.getvalue().lower()
    assert reason in error
    assert ("partial" if counts else "unverified") in error


@pytest.mark.usefixtures("_at_checkout")
def test_counts_looking_stdout_without_a_playwright_report_is_unverified(
    checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = checkout / "bin"
    executable(bin_dir / "npx", f"#!{sys.executable}\nprint('1 passed in 1.00s')\n")
    monkeypatch.setenv("PATH", str(bin_dir), prepend=os.pathsep)
    with _patch_overlays(_PLAYWRIGHT_ARGS_OVERLAY), pytest.raises(BrowserRunExit) as failure:
        call_command("e2e", "in-tree", config="unit.config.ts", stderr=StringIO())
    assert failure.value.state == "unverified"
    assert failure.value.code == 1


@pytest.mark.usefixtures("_at_checkout")
@pytest.mark.parametrize("skipped", [True, False], ids=["skip-with-pass-text", "pass-with-silent-reporter"])
def test_the_completed_playwright_report_decides_what_a_custom_reporter_ran(
    checkout: Path, monkeypatch: pytest.MonkeyPatch, *, skipped: bool
) -> None:
    bin_dir = checkout / "bin"
    executable(
        bin_dir / "npx",
        f"#!{sys.executable}\n"
        "import json, os, pathlib\n"
        f"counts = {{'skipped': 2}} if {skipped!r} else {{'passed': 2}}\n"
        "if destination := os.environ.get('T3_PLAYWRIGHT_COUNTS_FILE'):\n"
        "    pathlib.Path(destination).write_text(json.dumps(counts))\n"
        f"if {skipped!r}: print('Running 2 tests using 1 worker\\n  2 passed (1.0s)')\n",
    )
    monkeypatch.setenv("PATH", str(bin_dir), prepend=os.pathsep)
    with _patch_overlays(_PLAYWRIGHT_ARGS_OVERLAY):
        if skipped:
            error = StringIO()
            with pytest.raises(SystemExit) as failure:
                call_command("e2e", "in-tree", config="unit.config.ts", stderr=error)
            assert failure.value.code == 1
            assert "2 skipped" in error.getvalue()
        else:
            assert call_command("e2e", "in-tree", config="unit.config.ts") == "E2E passed."


class TestRefusesRatherThanRunTheWrongThing:
    @pytest.mark.usefixtures("_at_checkout")
    def test_a_spec_the_overlay_maps_to_no_config_is_refused(
        self, popen: MagicMock, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with _patch_overlays(_PLAYWRIGHT_ARGS_OVERLAY), pytest.raises(SystemExit) as exc:
            call_command("e2e", "in-tree", test_path="e2e/smoke/login.spec.ts")

        assert exc.value.code == 2
        assert popen.call_count == 0
        err = capsys.readouterr().err
        assert "e2e/smoke/login.spec.ts" in err
        assert "--config" in err

    def test_a_cwd_outside_a_checkout_is_refused(
        self, tmp_path: Path, popen: MagicMock, capsys: pytest.CaptureFixture[str]
    ) -> None:
        loose = tmp_path / "not-a-repo"
        loose.mkdir()
        with (
            patch.dict(os.environ, {"FACTORY_INVOCATION_CWD": str(loose)}),
            _patch_overlays(_PLAYWRIGHT_ARGS_OVERLAY),
            pytest.raises(SystemExit) as exc,
        ):
            call_command("e2e", "in-tree", test_path="e2e/api/")

        assert exc.value.code == 2
        assert popen.call_count == 0
        err = capsys.readouterr().err
        assert str(loose) in err
        assert "not inside a git working tree" in err

    def test_a_checkout_without_the_e2e_dir_is_refused(
        self, tmp_path: Path, popen: MagicMock, capsys: pytest.CaptureFixture[str]
    ) -> None:
        bare = tmp_path / "backend"
        bare.mkdir()
        subprocess.run([_GIT, "init", "-q", "-b", "main"], cwd=bare, check=True, capture_output=True)
        with (
            patch.dict(os.environ, {"FACTORY_INVOCATION_CWD": str(bare)}),
            _patch_overlays(_PLAYWRIGHT_ARGS_OVERLAY),
            pytest.raises(SystemExit) as exc,
        ):
            call_command("e2e", "in-tree", config="unit.config.ts")

        assert exc.value.code == 2
        assert popen.call_count == 0
        err = capsys.readouterr().err
        assert str(bare.resolve()) in err
        assert "has no 'e2e' directory" in err


class TestASpecOutsideTheLaneDirIsRefused:
    """A foreign absolute spec matches nothing under Playwright's cwd — a vacuous pass."""

    def test_an_absolute_spec_from_another_tree_is_refused(self, checkout: Path, tmp_path: Path) -> None:
        with (
            patch.dict(os.environ, {"FACTORY_INVOCATION_CWD": str(checkout)}),
            pytest.raises(in_tree_mod.SpecOutsideLaneDirError),
        ):
            in_tree_mod.resolve_run(
                test_path=str(tmp_path / "other-repo" / "e2e" / "api" / "checkout.spec.ts"),
                config="unit.config.ts",
                overlay=StubOverlay(),
            )


class TestRunsFromASubdirectoryOfTheCheckout:
    def test_the_checkout_root_is_resolved_not_the_cwd(self, checkout: Path, popen: MagicMock) -> None:
        with (
            patch.dict(os.environ, {"FACTORY_INVOCATION_CWD": str(checkout / "e2e" / "api")}),
            _patch_overlays(_PLAYWRIGHT_ARGS_OVERLAY),
        ):
            call_command("e2e", "in-tree", test_path="e2e/api/")

        assert Path(_invocation(popen)[1]) == checkout / "e2e"


_MISSING_BROWSER = "browserType.launch: Chromium distribution 'chrome' is not found at /opt/google/chrome/chrome"


@pytest.mark.usefixtures("_at_checkout")
@pytest.mark.parametrize(
    ("errors", "interrupted", "state"),
    [
        ([[_MISSING_BROWSER]], False, "environment"),
        ([[_MISSING_BROWSER], [_MISSING_BROWSER]], False, "environment"),
        ([[_MISSING_BROWSER]], True, "partial"),
        ([["assertion failed"]], False, "red"),
        ([[_MISSING_BROWSER], ["assertion failed"]], False, "red"),
        ([[_MISSING_BROWSER, "assertion failed"]], False, "red"),
        ([["SSO redirect_uri_mismatch: http://localhost:4200/callback"]], False, "environment"),
        ([["SSO redirect_uri_mismatch: https://localhost.example.test/callback"]], False, "red"),
        ([["page.goto: net::ERR_CONNECTION_REFUSED at http://localhost:4200"]], False, "red"),
    ],
)
def test_browser_prerequisites_are_classified_from_each_reported_failure(
    checkout: Path,
    monkeypatch: pytest.MonkeyPatch,
    errors: list[list[str]],
    *,
    interrupted: bool,
    state: str,
) -> None:
    bin_dir = checkout / "bin"
    executable(
        bin_dir / "npx",
        "#!/usr/bin/env node\n"
        "const Reporter = require(process.env.PW_TEST_REPORTER);\n"
        "const reporter = new Reporter();\n"
        f"const tests = {json.dumps(errors)}.map(messages => ({{ outcome: () => 'unexpected', "
        "results: [{status: 'failed', errors: messages.map(message => ({message}))}] }));\n"
        f"if ({json.dumps(interrupted)}) tests.push({{outcome: () => 'skipped', "
        "results: [{status:'interrupted'}]});\n"
        "reporter.onBegin({}, {allTests: () => tests});\n"
        "console.error(tests[0].results[0].errors[0].message);\n"
        f"if ({json.dumps(errors == [['assertion failed']])}) "
        f"console.log({json.dumps('Error: ' + _MISSING_BROWSER)});\n"
        "reporter.onEnd({status: 'failed'});\nprocess.exitCode = 1;\n",
    )
    monkeypatch.setenv("PATH", str(bin_dir), prepend=os.pathsep)
    with _patch_overlays(_PLAYWRIGHT_ARGS_OVERLAY), pytest.raises(BrowserRunExit) as failure:
        call_command("e2e", "in-tree", config="unit.config.ts", stderr=StringIO())
    assert failure.value.state == state
    assert failure.value.code == 1
