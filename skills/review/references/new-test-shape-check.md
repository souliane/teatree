# New-test shape check

## New-Test Shape Check (Non-Negotiable)

When the diff adds or modifies test files, verify the new tests follow the repo's test-writing doctrine (see the target repository’s agent instructions and teatree’s [Test-Writing Doctrine](../../../docs/blueprint/agent-guide-testing.md#test-writing-doctrine)):

1. **Mock density.** If a new test file is mostly `Mock()`, `patch()`, `MagicMock`, or `mock.call_args` assertions, flag it. Ask: could this have been a Django test client call, a `call_command` invocation, a real `tmp_path` git repo, or a Playwright E2E?
2. **Mock targets.** Mocks should hit unstoppable externals only — network (GitLab, Slack, Sentry), clock, `pass`, third-party subprocesses. Mocking teatree code, Django models, filesystem under `tmp_path`, or `git` itself is a finding.
3. **Missing integration coverage.** If the diff adds a view, a management command, or a new CLI surface and only ships unit tests, flag it — the happy path belongs in an integration test.
4. **One integration test per scenario.** When an acceptance row names a scenario id, one integration test names and asserts it, and unit tests only add rare edge branches. A crowd of small unit tests beside it, or a test that does not run the flow, is a nit. A row whose id has no test at all fails as that row, nothing more.
5. **Coverage preservation.** Any test rebalancing (removing units, adding integration) must keep the coverage gate satisfied. Report the before/after coverage number in the review.

Accept a mock-heavy test only when the PR description justifies why a higher-level test couldn't cover the same behavior (e.g., a rare error branch that's painful to trigger through the real entry point).
