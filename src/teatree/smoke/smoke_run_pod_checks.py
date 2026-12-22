"""The smoke checks a run makes in its own pod: the browser, its checkouts, the tests, the hooks and its settings."""

from teatree.agents.claude_cli_spawn import AUTO_MEMORY_SETTING
from teatree.smoke.smoke_check import Check

SLOT_CHECKS: tuple[Check, ...] = (
    Check(
        "slot-browser",
        "e2e in a slot",
        "Start the headless browser in the slot and load the sign-in page of the test environment, "
        "{sign_in_page}. Do not sign in.",
        "That one page.",
        "the browser start state and the HTTP status",
    ),
    Check(
        "dashboard-e2e",
        "dashboard in a browser",
        "Run one named dashboard browser scenario headless in the slot against a dashboard started on sample data, "
        "and save one screenshot of the page. The scenario is "
        "`e2e/dash/test_health.py::test_verdict_lead_and_the_three_bands_render`. The screenshot goes to the run's "
        "artifacts directory (T3_E2E_ARTIFACTS_DIR) and is attached to the merge request as evidence, labelled "
        "'sample data, slot-local'. A missing browser or test plugin is blocked, not failed.",
        "A throwaway dashboard on sample data; no factory data.",
        "the scenario name, passed or failed, screenshot saved or not",
    ),
    Check(
        "claim-worktree",
        "claim",
        "Read the worktree the claim made for this issue: it exists, is registered to this ticket and comes from "
        "a clone with a forge origin.",
        "The worktree of this issue.",
        "the registered state and the origin kind, never a path with a name in it",
    ),
    Check(
        "slot-tests",
        "tests in a slot",
        "Run one named test file through the factory's test verb in the slot.",
        "One fast test file of this repo.",
        "the exit state and the number of tests",
    ),
    Check(
        "hooks",
        "worktree hooks",
        "Make one empty commit in the worktree so its commit and push hooks run, and run the gate verb once.",
        "The worktree of this issue.",
        "the hooks that ran and the exit state of each",
    ),
    Check(
        "slot-mirrored-hooks",
        "worktree hooks",
        "In this run's checkout of a private repository of the workspace list, make one empty commit "
        "so its commit hooks run, including those from a hook repository the worker mirrored for the slot; then "
        "remove that commit and push nothing. A run with no private checkout: record this entry as blocked, "
        "evidence 'no private checkout', fix 'put a private repository on the smoke ticket's repositories before "
        "its task starts'.",
        "The private repository checkout of this issue; nothing is pushed.",
        "the hooks that ran, the exit state of each and the mirrored hook repositories by name",
    ),
    Check(
        "factory-settings",
        "agent settings",
        "Read the settings this run's own Claude process started with, and list this run's memory directory under "
        f"~/.claude/projects: {AUTO_MEMORY_SETTING} is false and the directory holds no file.",
        "This run's own process and memory directory.",
        f"the {AUTO_MEMORY_SETTING} value and the number of files, never a file's text",
    ),
    Check(
        "run-placement",
        "where a run is placed",
        "Read the worker's start-up log for the line that says where agent runs are placed: in a Job each, or in "
        "slots, and the reason it names.",
        "The worker's own log; nothing is started.",
        "the placement line and its reason, as logged",
    ),
)
