# Evidence capture — screenshot and video recipes

The recipes behind `/t3:e2e` § "Screenshot Sanity Check" and § "Video Sanity Check". Those sections carry the evidence bar; this file carries the Playwright settle and red-box code, the pixel-count gate details, the ffprobe pre-roll check, and the Playwright pitfalls `/t3:e2e` § "Writing a spec" links to.

## Recorded run results

The browser command streams the runner output. Playwright loads the checkout's original config and adds an outcome reporter alongside the checkout's reporters. A missing or unreadable Playwright report is unverified. The pytest runner reads console totals and uses its JUnit report for failure messages. An interrupted or otherwise incomplete run is partial. When every failure points to a recognized browser prerequisite, the command reports the prerequisite and preserves the work item's prior result if the only remaining tests were intentionally skipped or blocked by failed setup projects. For other unsuccessful runs, the recipe keeps the outcome and available counts. Only a green run advances the checkout SHAs used for the next run. Screenshots and videos from partial runs remain available for diagnosis.

## Settle, red-box, and the pixel-count gate

```ts
await expect(page.getByTestId('expected-element')).toBeVisible();
await page.waitForLoadState('networkidle');
await page.screenshot({ path: `${process.env.T3_E2E_ARTIFACTS_DIR}/<TICKET>/<env>/step1.png` });
```

**Red-box the asserted element in DEV captures (evidence, not decoration).** A screenshot posted as evidence must make the asserted element obvious, not leave a reviewer hunting a full page for it. Before the capture, draw a saturated-red box around the element under assertion (a bright `outline`/`border` injected via `element.evaluate(...)`, or a Playwright highlight) so the captured PNG carries an unmissable marker on exactly the field/control the test verifies. This is the same red-box marker the write-test-plan evidence gate looks for in DEV captures — a deployed-env screenshot whose asserted element isn't visibly boxed reads as a generic page shot, not proof the specific behaviour rendered.

```ts
const el = page.getByTestId('default-widget-size');
await expect(el).toBeVisible();
await el.evaluate((n) => { n.style.outline = '4px solid #ff0000'; n.style.outlineOffset = '2px'; });
await el.scrollIntoViewIfNeeded();
await page.screenshot({ path: `${process.env.T3_E2E_ARTIFACTS_DIR}/<TICKET>/dev/step1.png` });
```

Capture the red-boxed shot only after the settle (visible + network idle) above — a red box around a not-yet-rendered element is no more evidence than a blank page.

**The red-box gate is a real pixel-count check — self-check before posting, not after a rejected post.** `t3 <overlay> e2e write-test-plan` rejects a `capture-matrix` image whose saturated-red pixel count is below the gate's minimum (`teatree.core.evidence.test_plan_validation._saturated_red_pixel_count`; a real highlighted crop clears it comfortably while a hidden-state / absence shot or a pre-red-box capture reads ~0 and is rejected). Two adjacent gates trip silently if you assemble carelessly:

- **A hidden-state or "element absent" screenshot has no red box to draw, so it scores ~0 and is rejected.** If an AC's evidence is the *absence* of an element, that AC's modality is `link-api` (a status/redirect), not a boxed screenshot — don't try to post an unboxed shot.
- **Byte-identical-image dedup (md5):** no two byte-identical images may appear in one manifest, and a `dev/` and `local/` capture of the same state can come out byte-identical — include each distinct state once, or ensure the two sides' bytes actually differ.
- **A re-run replaces a whole side, not one workflow:** supplying a `dev` (or `local`) block replaces that ENTIRE side — commits, `missing_on_dev`, and ALL its workflows. To update one workflow on a side, re-send every workflow for that side or the others vanish (workflows are keyed by name; `steps` persist across runs).

On the slower DEV stack the injected red box can render as ~0 px for a visible-element assertion even when the element is on screen (a timing/scroll/crop race the local stack doesn't hit). Mitigate by `scrollIntoViewIfNeeded()`, waiting for the outline to actually apply, and cropping so the outline is inside the captured region — before the screenshot, not after.

## Playwright pitfalls

Behaviours of the Playwright API and of common dev-server and sign-in setups that make a spec hang, pass for the wrong reason or test the wrong state.

- **`storageState: undefined` inherits the global setup state.** `test.use({ storageState: undefined })` means "use the default", so the test still runs signed in. For a truly unauthenticated test, use `test.use({ storageState: { cookies: [], origins: [] } })`.
- **A bare `.catch(() => {})` swallows the test timeout.** If the test budget runs out inside an awaited call wrapped this way, the timeout error is discarded and the test keeps running. Catch selectively, and rethrow any error whose message names the test timeout.
- **Debug calls in a catch block need short timeouts and their own catch.** After a failed navigation, `page.screenshot()` or `page.evaluate()` can hang as well, for example while waiting for fonts. Give each one a timeout of a few seconds.
- **`networkidle` waits for 500 ms with no network connection,** so a page that keeps polling (a dev server's hot-reload client, a live view) can hold it until the timeout. On such a page, wait for a URL, a response or an element instead.
- **A click that starts a long redirect chain** can exceed Playwright's post-click navigation wait. Single sign-on through several identity providers is a common case. Click with `noWaitAfter: true`, then wait for the target URL with its own timeout.
- **Routes match in reverse registration order.** The last handler registered wins, so register catch-all routes first and specific ones last. Leave out the trailing `/**` when only the exact path should match.
- **Pre-seed cookies that control dialogs.** Set the consent or banner cookie with `context.addCookies()` in global setup, before the first `goto`, instead of dismissing the dialog in every test. A dialog backdrop also dims an evidence outline below the red-box gate's threshold.
- **Clear storage with `addInitScript` before the app starts.** A warm-up `goto`, a `page.evaluate()` that clears storage, then a second `goto` can hang while an auth silent-renew redirect is in progress. Use one `goto`, clear storage in `page.addInitScript()`, and wait for `domcontentloaded`.
- **Read a saved session's expiry from its cookies,** not from the state file's modification time.

## Verifying a recording's pre-roll

The deterministic check is `teatree.core.evidence.video_evidence` (mirroring `teatree.core.evidence.test_plan_validation` for stills) — it shells ffprobe/ffmpeg to measure the leading blank/static run and refuses an over-budget pre-roll. Run it directly on any recording before posting:

```bash
# Verify one recording (exits non-zero on excessive blank/static pre-roll):
uv run python scripts/analyze_video.py "$T3_E2E_ARTIFACTS_DIR/<TICKET>/local/run.webm" --verify
```

This check is **machine-enforced by `write-test-plan`**: `t3 <overlay> e2e write-test-plan` runs `check_video_evidence` over every manifest `video` alongside the image gates and **refuses the write** (naming the dead-lead seconds) when a recording opens with excessive pre-roll — so a dead-lead video can never be cited by a plan. Without ffmpeg nothing can be measured, so the write is refused too; `--skip-validation` is the user-authorised bypass (the agent never sets it itself). The final-frame clarity is the author's discipline — capture so the recording holds the asserted end-state, then `--verify` the head.

## Evidence in a plan

- Settle the page, then outline the asserted area (a field, a panel or a row), never the whole page.
- One capture per step, directly under the step, which ends with its expected result. A later step that shows a screen already captured names that earlier step instead of a second capture, so each capture is cited once per edition.
- The alt text names what the picture shows, not the file.
- File names are `<step>-<slug>.png` under an environment folder; a capture states its environment, version and time.
- A video is attached to the evidence note and never committed to git.
- An outward plan written with `--body-file` also opens with a run table (one row per run: environment, version, date, the scenarios it covered) and records the team's verdict on each step (✅, or ⚠️/❌ and what differed). Its editions in two languages share scenario identifiers, steps, waits and captures, so a verdict holds in both.

## Named CI lanes

Run each registered spec at the merge request's pushed head on its lane's tenant and target. Post the runner's `lane.evidence.json` and any captures with `mcp__teatree__pr_post_test_plan` (CLI: `t3 <overlay> pr post-test-plan <mr-iid> --files`). Record the returned `posted_url` and `head_sha` with `mcp__teatree__record_e2e_run` (CLI: `t3 <overlay> lifecycle record-e2e-run <ticket> --spec <registered-path> --result green --head-sha <head_sha> --posted-url <posted_url>`). The recording command reads the note back and verifies the stored receipt for that repository, commit and spec. Post each receipt on its own note.

## A block for one request row

For an E2E task that names a request row, pass `--head-sha <request>:<sha>` to `t3 <overlay> ticket e2e-blocked`. Use a bare SHA only when one open request has that head. The command verifies the open request at the reported head before posting.

## Tenant names the suite maps

A name the tenant table's `runs_as` maps (`{"<named>": "<customer>"}`) signs in as that customer with no card. A mapping to a customer the suite does not list stops the run without a card.
