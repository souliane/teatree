import os
from pathlib import Path

import pytest

from teatree.core.management.commands._e2e_run_result import run_playwright_suite


@pytest.fixture
def pinned_playwright(tmp_path: Path) -> Path:
    modules = os.environ.get("T3_TEST_PLAYWRIGHT_MODULES")
    assert modules, "Set T3_TEST_PLAYWRIGHT_MODULES to the pinned test dependencies from dev/Dockerfile.test"
    (tmp_path / "node_modules").symlink_to(modules, target_is_directory=True)
    return tmp_path


@pytest.mark.parametrize("reporter_override", [[], ["--reporter=./config-reporter.cjs"]])
def test_the_pinned_playwright_cli_keeps_both_configured_reporters_and_attests_the_spec(
    pinned_playwright: Path, monkeypatch: pytest.MonkeyPatch, reporter_override: list[str]
) -> None:
    specs = pinned_playwright / "specs"
    specs.mkdir()
    spec = specs / "checkout.spec.js"
    spec.write_text("const {test} = require('@playwright/test'); test('checkout', () => {});")
    cli = pinned_playwright / "node_modules" / ".bin" / "playwright"
    (specs / "env-reporter.cjs").write_text(
        'const { writeFileSync } = require("node:fs");\n'
        "module.exports = class {\n"
        '  version() { return "v2"; }\n'
        "  onConfigure(config) { this.configFile = config.configFile; }\n"
        "  onBegin(suite) { this.titles = suite.allTests().map(test => test.title); }\n"
        '  onEnd() { writeFileSync("env.txt", [this.configFile, ...this.titles].join("\\n")); }\n'
        "};\n"
    )
    (pinned_playwright / "config-reporter.cjs").write_text(
        'module.exports = class { onEnd() { require("node:fs").writeFileSync("config.txt", "done"); } };'
    )
    config = pinned_playwright / "playwright.config.js"
    config.write_text('module.exports = { testDir: "./specs", reporter: "./config-reporter.cjs" };')
    monkeypatch.setenv("PW_TEST_REPORTER", "./env-reporter.cjs")

    result = run_playwright_suite(
        [str(cli), "test", *reporter_override], cwd=pinned_playwright, expected_spec=spec.resolve()
    )

    assert result.state == "green"
    assert (pinned_playwright / "config.txt").read_text() == "done"
    assert (pinned_playwright / "env.txt").read_text().splitlines() == [str(config), "checkout"]
