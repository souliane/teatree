const { writeFileSync } = require("node:fs");

function category(test) {
    const outcome = test.outcome();
    if (outcome === "expected") return "passed";
    if (outcome === "unexpected") return "failed";
    if (outcome !== "skipped") return outcome;
    if (test.results.some(result => result.status === "interrupted")) return "interrupted";
    return test.results.length && test.expectedStatus === "skipped" ? "skipped" : "did not run";
}

function hasFailedDependency(project, dependencies, failed, seen = new Set()) {
    if (seen.has(project)) return false;
    seen.add(project);
    return dependencies.get(project)?.some(dependency =>
        failed.has(dependency) || hasFailedDependency(dependency, dependencies, failed, seen));
}

function specFile(test) {
    let suite = test.parent;
    while (suite && suite.type !== "file") suite = suite.parent;
    return suite?.location?.file;
}

module.exports = class ExecutionCounts {
    globalErrors = [];

    onError(error) {
        this.globalErrors.push([error.message || error.value || ""]);
    }

    onBegin(config, suite) {
        this.suite = suite;
        const delimiter = process.argv.indexOf("--");
        const flags = process.argv.slice(2, delimiter < 0 ? undefined : delimiter);
        const projects = flags.includes("--no-deps") ? [] : config.projects ?? [];
        const byName = new Map(projects.map(project => [project.name, project]));
        this.dependencies = new Map(projects.map(project => [
            project, (project.dependencies ?? []).map(name => byName.get(name)),
        ]));
    }

    onEnd(result) {
        const counts = {};
        const failures = [...this.globalErrors];
        if (failures.length) counts.errors = failures.length;
        const expectedSpec = process.env.T3_PLAYWRIGHT_EXPECTED_SPEC;
        const outcomes = (this.suite?.allTests() ?? []).map(test => [test, category(test)]);
        const failed = new Set(outcomes.filter(([, status]) => status === "failed")
            .map(([test]) => test.parent?.project()).filter(Boolean));
        for (const [test, outcome] of outcomes) {
            const blocked = outcome === "did not run" && !test.results.length &&
                hasFailedDependency(test.parent?.project(), this.dependencies, failed);
            const status = blocked ? "blocked by dependencies" : outcome;
            counts[status] = (counts[status] || 0) + 1;
            if (status === "failed") {
                failures.push(test.results.flatMap(attempt =>
                    attempt.errors.length ? attempt.errors.map(error => error.message || error.value || "") : [""]
                ));
            }
            if (!expectedSpec || specFile(test) !== expectedSpec) continue;
            if (status === "passed" || status === "flaky") {
                counts.spec_passed = (counts.spec_passed || 0) + 1;
            } else if (status === "failed" && test.results.some(run => run.status === "failed" || run.status === "timedOut")) {
                counts.spec_failed = (counts.spec_failed || 0) + 1;
            }
        }
        const stopped = ["interrupted", "timedout"].includes(result.status);
        writeFileSync(process.env.T3_PLAYWRIGHT_COUNTS_FILE, JSON.stringify({counts, failures, stopped}));
    }

    printsToStdio() {
        return false;
    }
};
