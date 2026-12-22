import os
import shutil
import subprocess
import sys
from contextlib import nullcontext
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.test import override_settings

from teatree.core.intake.e2e_workitem import load_recipe
from teatree.core.management.commands import _e2e_runners
from teatree.core.management.commands._e2e_run_result import BrowserRunExit, run_playwright_suite
from teatree.core.models import Ticket, Worktree
from tests._git_repo import make_git_repo
from tests.teatree_core.management_commands._overlays import (
    _EXTERNAL_RUNNER_OVERLAY,
    _PROJECT_RUNNER_OVERLAY,
    SETTINGS,
    _patch_overlays,
)

_TEST = 'const { test } = require("@playwright/test");\n'
_CHROME = "browserType.launch: Chromium distribution 'chrome' is not found at /opt/google/chrome/chrome"
_SSO = "SSO redirect_uri_mismatch: http://localhost:4200/callback"


@pytest.fixture(scope="module", params=["1.51.1", "1.60.0"])
def playwright_modules(tmp_path_factory: pytest.TempPathFactory, request: pytest.FixtureRequest) -> Path:
    install = tmp_path_factory.mktemp("playwright-install")
    npm = shutil.which("npm")
    assert npm is not None
    subprocess.run(
        [npm, "install", "--ignore-scripts", "--no-audit", "--no-fund", f"@playwright/test@{request.param}"],
        cwd=install,
        check=True,
        timeout=90,
    )
    return install / "node_modules"


@pytest.fixture
def browser_suite(tmp_path: Path, playwright_modules: Path) -> Path:
    suite = tmp_path / "playwright"
    suite.mkdir()
    (suite / "node_modules").symlink_to(playwright_modules, target_is_directory=True)
    return suite


@pytest.mark.parametrize("reporter_override", [[], ["--reporter=line,./configured.cjs"]])
@pytest.mark.parametrize("playwright_modules", ["1.51.1", "1.57.0", "1.60.0"], indirect=True)
def test_pinned_cli_keeps_both_the_suite_reporter_and_the_additional_reporter(
    browser_suite: Path, reporter_override: list[str]
) -> None:
    (browser_suite / "playwright.config.cjs").write_text(
        'module.exports = { reporter: [["./configured.cjs", { marker: "configured" }]], testDir: "./specs" };'
    )
    specs = browser_suite / "specs"
    specs.mkdir()
    (specs / "example.spec.cjs").write_text(_TEST + 'test("browserless", () => {});')
    for reporter in (browser_suite / "configured.cjs", specs / "extra.cjs"):
        reporter.write_text(
            'const { writeFileSync } = require("node:fs");\n'
            "module.exports = class {\n"
            '  constructor(options) { this.marker = options.marker || "default"; }\n'
            f'  onBegin(config) {{ writeFileSync("{reporter.stem}.config.txt", config.configFile); }}\n'
            f'  onEnd() {{ writeFileSync("{reporter.stem}.txt", this.marker); }}\n'
            "};\n"
        )

    result = run_playwright_suite(
        ["npx", "playwright", "test", *reporter_override],
        cwd=browser_suite,
        env={**os.environ, "PW_TEST_REPORTER": "./extra.cjs"},
    )
    assert (result.state, result.summary) == ("green", "1 passed")
    assert (browser_suite / "configured.txt").read_text() == ("default" if reporter_override else "configured")
    assert (browser_suite / "extra.txt").read_text() == "default"
    for name in ("configured", "extra"):
        assert Path((browser_suite / f"{name}.config.txt").read_text()) == browser_suite / "playwright.config.cjs"


def test_a_run_that_leaves_no_counts_stays_unverified_and_names_what_the_runner_said(tmp_path: Path) -> None:
    command = [sys.executable, "-c", "import sys; sys.stderr.write('Error: no tests config\\n\\n'); sys.exit(1)"]

    result = run_playwright_suite(command, cwd=tmp_path, env=dict(os.environ))

    assert (result.code, result.state) == (1, "unverified")
    assert result.summary == "the browser counts could not be read; the runner said: Error: no tests config"


def _work_item(checkout: Path) -> Ticket:
    ticket = Ticket.objects.create(overlay="test", issue_url="https://github.com/o/r/issues/851")
    Worktree.objects.create(
        ticket=ticket, overlay="test", repo_path="backend", branch="main", extra={"worktree_path": str(checkout)}
    )
    return ticket


@pytest.mark.django_db
class TestWorkItemPlaywrightResults:
    @pytest.mark.parametrize(
        ("setup_error", "other_project", "expected"),
        [
            pytest.param(_CHROME, "", "environment", id="missing-chrome"),
            pytest.param(_SSO, "", "environment", id="rejected-sso"),
            pytest.param("", "", "partial", id="interrupted"),
            pytest.param(_CHROME, "dependent", "environment", id="projects-sharing-a-name"),
            pytest.param(_CHROME, "skips", "environment", id="deliberate-skip"),
        ],
    )
    def test_distinguishes_blocked_projects_from_an_interrupted_run(
        self, browser_suite: Path, monkeypatch: pytest.MonkeyPatch, setup_error: str, other_project: str, expected: str
    ) -> None:
        extra = f', {{ name: "{other_project}", testMatch: "independent.spec.cjs" }}' if other_project else ""
        (browser_suite / "playwright.config.cjs").write_text(
            "module.exports = { workers: 1, projects: ["
            '{ name: "setup", testMatch: "setup.spec.cjs" },'
            '{ name: "dependent", testMatch: "dependent.spec.cjs", dependencies: ["setup"] }'
            f"{extra}] }};"
        )
        (browser_suite / "setup.spec.cjs").write_text(
            _TEST + 'test("setup", () => { if (process.env.SETUP_ERROR) throw Error(process.env.SETUP_ERROR); });'
        )
        (browser_suite / "dependent.spec.cjs").write_text(
            _TEST + 'test("dependent", async () => { if (process.env.INTERRUPT_TEST) {'
            'process.kill(process.ppid, "SIGINT"); await new Promise(resolve => setTimeout(resolve, 5000)); } });'
        )
        (browser_suite / "independent.spec.cjs").write_text(
            _TEST
            + ('test.skip("independent", () => {});' if other_project == "skips" else 'test("independent", () => {});')
        )
        ticket = _work_item(make_git_repo(browser_suite.parent / "backend"))
        monkeypatch.setenv("BASE_URL", "https://dev.example")
        with (
            _patch_overlays(_EXTERNAL_RUNNER_OVERLAY),
            override_settings(**SETTINGS),
            patch.object(_e2e_runners, "resolve_external_specs_path", return_value=nullcontext(browser_suite)),
        ):
            call_command("e2e", "run", str(ticket.pk), target="dev")
            ticket.refresh_from_db()
            previous = load_recipe(ticket).last_run
            assert previous is not None
            assert previous["result"] == "green"

            if setup_error:
                monkeypatch.setenv("SETUP_ERROR", setup_error)
            else:
                monkeypatch.setenv("INTERRUPT_TEST", "1")
            with pytest.raises(BrowserRunExit) as failure:
                call_command("e2e", "run", str(ticket.pk), target="dev", stderr=StringIO())

        ticket.refresh_from_db()
        current = load_recipe(ticket).last_run
        assert current is not None
        if expected == "environment":
            assert current == previous
        else:
            assert current["result"] == "partial"
        assert failure.value.state == expected


@pytest.mark.django_db
class TestWorkItemPytestResults:
    @pytest.mark.parametrize(
        ("problem", "expected", "stop_in_teardown"),
        [
            pytest.param(_CHROME, "environment", False, id="missing-chrome"),
            pytest.param(_SSO, "environment", False, id="rejected-sso"),
            pytest.param("broken", "red", False, id="ordinary-failure"),
            pytest.param(_CHROME, "partial", True, id="stopped-after-teardown-error"),
        ],
    )
    def test_project_suite_preserves_the_prior_result_only_for_a_browser_prerequisite(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, problem: str, expected: str, *, stop_in_teardown: bool
    ) -> None:
        checkout = make_git_repo(tmp_path / "backend")
        if stop_in_teardown:
            (checkout / "pytest.ini").write_text("[pytest]\naddopts = -x\n")
            monkeypatch.setenv("BROWSER_FAIL_IN_TEARDOWN", "1")
        suite = checkout / "e2e"
        suite.mkdir()
        (suite / "__init__.py").touch()
        (suite / "settings.py").write_text("SECRET_KEY = 'test'\n")
        (suite / "test_browser.py").write_text(
            "import os\n"
            "import pytest\n\n"
            "@pytest.fixture\n"
            "def browser():\n"
            "    problem = os.environ.get('BROWSER_PROBLEM')\n"
            "    teardown = os.environ.get('BROWSER_FAIL_IN_TEARDOWN')\n"
            "    if problem and not teardown:\n"
            "        raise RuntimeError(problem)\n"
            "    yield\n"
            "    if problem and teardown:\n"
            "        raise RuntimeError(problem)\n\n"
            "def test_browser(browser):\n"
            "    pass\n\n"
            "def test_would_run_after_browser():\n"
            "    pass\n"
        )
        uv = tmp_path / "uv"
        uv.write_text(
            f"#!{sys.executable}\nimport os\nimport sys\n"
            "os.execv(sys.executable, [sys.executable, '-m', 'pytest', '-p', 'pytest_django.plugin',"
            " '-p', 'pytest_cov.plugin', *sys.argv[3:]])\n"
        )
        uv.chmod(0o755)
        monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
        monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
        monkeypatch.chdir(checkout)
        ticket = _work_item(checkout)
        with _patch_overlays(_PROJECT_RUNNER_OVERLAY), override_settings(**SETTINGS):
            call_command("e2e", "run", str(ticket.pk), docker=False)
            ticket.refresh_from_db()
            previous = load_recipe(ticket).last_run
            assert previous is not None
            assert previous["result"] == "green"

            monkeypatch.setenv("BROWSER_PROBLEM", problem)
            with pytest.raises(BrowserRunExit) as failure:
                call_command("e2e", "run", str(ticket.pk), docker=False, stderr=StringIO())

        ticket.refresh_from_db()
        current = load_recipe(ticket).last_run
        assert current is not None
        if expected == "environment":
            assert current == previous
        else:
            assert current["result"] == expected
        assert failure.value.state == expected
