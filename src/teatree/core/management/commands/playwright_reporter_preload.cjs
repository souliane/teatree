const { existsSync, realpathSync } = require("node:fs");
const { createRequire } = require("node:module");
const { basename, dirname, join } = require("node:path");

function appendCountsReporter(loadConfig) {
    return async function (...args) {
        const loaded = await loadConfig(...args);
        loaded?.config.reporter.push([join(__dirname, "playwright_counts.cjs")]);
        return loaded;
    };
}

function registerReporter(cli) {
    const cliPackage = join(dirname(cli), "package.json");
    if (!existsSync(cliPackage) || !["playwright", "@playwright/test"].includes(require(cliPackage).name)) return;

    const playwright = createRequire(cli).resolve("playwright/package.json");
    const common = join(dirname(playwright), "lib", "common");
    const standalone = join(common, "configLoader.js");
    const modulePath = require.resolve(existsSync(standalone) ? standalone : common);
    const exports = require(modulePath);
    const loader = exports.configLoader ?? exports;
    const load = loader.loadConfigFromFile ? "loadConfigFromFile" : "loadConfigFromFileRestartIfNeeded";
    const augmented = { ...loader, [load]: appendCountsReporter(loader[load]) };
    // Playwright's bundled modules expose read-only exports.
    require.cache[modulePath].exports = exports.configLoader ? { ...exports, configLoader: augmented } : augmented;
}

if (process.argv[2] === "test" && ["playwright", "cli.js"].includes(basename(process.argv[1]))) {
    registerReporter(realpathSync(process.argv[1]));
}
