# Architectural Anti-Pattern Catalog

Generated from `src/teatree/quality/antipatterns.yaml` by
`scripts/hooks/generate_antipattern_catalog.py`. Do not edit by hand —
edit the YAML and regenerate.

This is the single source of truth feeding the three review tiers:
design-time (`architecture-design`), per-PR deterministic
(`scripts/hooks/check_antipatterns.py`, manual stage), and periodic
holistic (`architectural-review`).

**44 entries** — 4 greppable, 40 judgement.

## Index

- [Test function with no assertion](#assert-nothing-test) — high, judgement
- [Lower-level module importing a higher-level one](#backwards-dependency-edge) — high, judgement
- [Test that writes its own baseline / snapshot](#baseline-auto-accept) — high, judgement
- [One concept edited in N files](#concept-with-many-owners) — high, judgement
- [Destructive op reachable without its guard](#destructive-op-outside-its-guard) — high, judgement
- [FloatField for currency](#float-for-money) — high, judgement
- [Liveness path hard-fails a transient and locks the factory out](#gate-fails-closed-on-transient) — high, judgement
- [Security or merge gate fails open on exception](#gate-fails-open-on-error) — high, judgement
- [Gate classifies read-vs-write by verb instead of effective mutation](#gate-ignores-effective-write-semantics) — high, judgement
- [Gate performs the guarded side effect before concluding refusal](#gate-side-effect-before-verdict) — high, judgement
- [GET request with side effects](#get-with-side-effects) — high, greppable
- [Hand-copied constant or list](#hand-copied-list) — high, judgement
- [A shared path that needs one connector](#hard-connector-dependency) — high, judgement
- [Strip a qualifier to force an identity match](#identity-strip-to-match) — high, greppable
- [select_for_update() outside atomic()](#locked-read-the-backend-cannot-honour) — high, judgement
- [Long I/O inside the control-plane write transaction](#long-io-holds-control-lock) — high, judgement
- [One item's exception aborts the whole sweep](#loop-scanner-no-fault-isolation) — high, judgement
- [Deployment-mode question asked outside its home](#mode-branch-outside-its-home) — high, judgement
- [Same fact in two co-equal stores with no authority](#multi-store-no-arbiter) — high, judgement
- [Canonicalization that is not idempotent](#non-idempotent-canonicalization) — high, judgement
- [Deny handler keyed on a tool no matcher delivers](#phantom-gate) — high, greppable
- [Second entry point to one concept](#second-entry-point) — high, judgement
- [Authorization resting on a self-declared identity string](#self-declared-identity-authorization) — high, judgement
- [Shared predicate tightened for one caller's safety needs](#shared-predicate-tightened-for-one-caller) — high, judgement
- [Feature merged but not in force](#shipped-inert) — high, judgement
- [Work can stall indefinitely with nothing raising an alarm](#silent-freeze) — high, judgement
- [Command reports success on a failure it printed](#silent-success-on-failure) — high, judgement
- [Test mocks the behaviour it is supposed to exercise](#test-mocks-the-unit-under-test) — high, judgement
- [Unattended scan files its candidates as issues](#unattended-scan-files-candidates) — high, judgement
- [Absent, unreadable or stale signal reported as a definite verdict](#unknown-reported-as-verdict) — high, judgement
- [Guard green only where the defect cannot appear](#vacuous-guard) — high, judgement
- [Credential checked for the kind of account behind it](#account-kind-check-on-a-token) — medium, judgement
- [File placed outside the package whose concern it shares](#file-outside-its-package) — medium, judgement
- [Identity matching that depends on the filesystem](#fs-dependent-identity-matching) — medium, judgement
- [Module past the health threshold](#god-module) — medium, judgement
- [Business logic in a view or management command](#logic-in-view-or-command) — medium, judgement
- [Overlay re-wraps a platform API instead of using the extension point](#plugin-wraps-platform-api) — medium, judgement
- [Signal carrying core domain flow](#signal-for-core-flow) — medium, greppable
- [Fallback chain that hides the primary failure](#silent-fallback-chain) — medium, judgement
- [List/fetch reads only the first page](#silent-truncation-pagination) — medium, judgement
- [Test that claims isolation but reads the venue it runs in](#test-reads-the-ambient-venue) — medium, judgement
- [New configurable surface that was not earned](#unearned-configurable-surface) — medium, judgement
- [Multi-line comment block narrating what the code already says](#comment-block-narrates-code) — low, judgement
- [Documentation prose that restates the code instead of capturing architecture](#doc-prose-restates-code) — low, judgement

## Strip a qualifier to force an identity match

<a id="identity-strip-to-match"></a>

- **id:** `identity-strip-to-match`
- **severity:** high
- **detection:** greppable
- **grep hint:** `\.split\(":"\)\[-1\]|\.rsplit\(":", ?1\)\[-1\]`
- **linter:** _(none — gap)_
- **consumers:** architecture-design, architectural-review, linter
- **refs:** arch-design-check-8, identity-normalization-skill-note

**Anti-pattern.** Dropping a namespace/scope/prefix off one side (split(":")[-1], rsplit("/", 1)[-1], removeprefix) so an under-qualified reference matches a qualified key. Stripping discards qualifying information and silently conflates genuinely distinct entities.

**Preferred.** Canonicalize UP to the fully-qualified form at every boundary through one source-of-truth normalization function; never strip down to make a comparison succeed.

## Canonicalization that is not idempotent

<a id="non-idempotent-canonicalization"></a>

- **id:** `non-idempotent-canonicalization`
- **severity:** high
- **detection:** judgement
- **linter:** _(none — gap)_
- **consumers:** architecture-design, architectural-review
- **refs:** arch-design-check-8

**Anti-pattern.** A normalize() whose output, fed back in, differs from its first output — so the same logical identity resolves differently depending on how many times it was passed through the boundary.

**Preferred.** normalize(normalize(x)) == normalize(x) for every input; assert idempotence in a test against the real corpus of forms.

## Identity matching that depends on the filesystem

<a id="fs-dependent-identity-matching"></a>

- **id:** `fs-dependent-identity-matching`
- **severity:** medium
- **detection:** judgement
- **linter:** _(none — gap)_
- **consumers:** architecture-design, architectural-review
- **refs:** arch-design-check-8

**Anti-pattern.** Resolving whether two references denote the same entity by touching the filesystem (case-folding via the OS, realpath, glob) — so the same inputs match on one machine and not another.

**Preferred.** Decide identity from the canonical string form alone; keep matching pure and platform-independent. Read the filesystem only to act, never to decide identity.

## Security or merge gate fails open on exception

<a id="gate-fails-open-on-error"></a>

- **id:** `gate-fails-open-on-error`
- **severity:** high
- **detection:** judgement
- **linter:** _(none — gap)_
- **consumers:** architecture-design, architectural-review
- **refs:** enforcement-gate-family

**Anti-pattern.** A gate that protects a privacy/merge/publish boundary swallows an exception and returns "allow", so a transient error silently disables the protection. Empty input is the same defect wearing a different hat: a helper that degrades to a neutral value (empty set, None, 0) both when the answer is genuinely empty AND when its dependency is unavailable, feeding a caller that reads "empty" as "safe to proceed".

**Preferred.** A boundary-protecting gate fails CLOSED — an error denies, and so does an empty the gate cannot prove is genuine. Only liveness paths fail open, and never the public-egress leak gate.

## Liveness path hard-fails a transient and locks the factory out

<a id="gate-fails-closed-on-transient"></a>

- **id:** `gate-fails-closed-on-transient`
- **severity:** high
- **detection:** judgement
- **linter:** _(none — gap)_
- **consumers:** architecture-design, architectural-review
- **refs:** enforcement-gate-family, gate-self-rescue-note

**Anti-pattern.** An always-on liveness gate hard-denies on a transient/broken-env condition, so a recoverable blip locks the factory out with no self-rescue.

**Preferred.** Route liveness denials through a shared fail-open chokepoint with an always-allow-listed self-rescue command and an out-of-repo kill-switch.

## Gate classifies read-vs-write by verb instead of effective mutation

<a id="gate-ignores-effective-write-semantics"></a>

- **id:** `gate-ignores-effective-write-semantics`
- **severity:** high
- **detection:** judgement
- **linter:** _(none — gap)_
- **eval invariant:** `no_raw_review_post`
- **consumers:** architecture-design, architectural-review, eval
- **refs:** effective-method-classifier, gh-glab-last-wins-finding

**Anti-pattern.** Deciding whether a forge command is a read or a write by the literal verb/tool-name or the mere presence of a method flag, so a last-wins -X/--method override (gh/glab) bypasses the write gate. The same holds for option spellings: a parser that knows only `-d` and `--data` reads `curl -sd x`, `gh pr create -dt x` or `--data-ascii x` as carrying no body.

**Preferred.** Classify by EFFECTIVE HTTP method — last -X/--method wins; body/field flags default to POST — mirroring the transcript-conformance effective-method classifier. Read the argv as the tool does (clusters, aliases, attached values), through one reader that detection and extraction both consume.

## Shared predicate tightened for one caller's safety needs

<a id="shared-predicate-tightened-for-one-caller"></a>

- **id:** `shared-predicate-tightened-for-one-caller`
- **severity:** high
- **detection:** judgement
- **linter:** _(none — gap)_
- **consumers:** architecture-design, architectural-review, eval
- **refs:** arch-design-check-9

**Anti-pattern.** Adding a liveness/strictness gate, or a new None/False path, to a function several callers share, to suit the one caller being fixed. Every other caller silently inherits the stricter verdict: a park/defer decision that never needed the check a release decision needs now flips on it.

**Preferred.** Enumerate every caller tree-wide first and name the decision each makes. When their requirements differ, add a strict variant for the caller that needs it, leave the shared predicate as it was, and pin the untouched caller with a test.

## Deny handler keyed on a tool no matcher delivers

<a id="phantom-gate"></a>

- **id:** `phantom-gate`
- **severity:** high
- **detection:** greppable
- **grep hint:** `phantom_reason\s*=\s*\w`
- **linter:** `gate-liveness`
- **consumers:** architecture-design, architectural-review, eval
- **refs:** gate-liveness-corpus, phantom-gate-roster

**Anti-pattern.** A correct-looking deny handler keyed on a tool/skill that no registered hooks.json matcher delivers to its event, so the gate never fires in production despite passing its unit test.

**Preferred.** Add a gate-liveness corpus row asserting reachability (the matched tool is delivered to the handler's event); a handler whose tool is absent from every matcher is xfail-tracked as a known phantom, never silently shipped.

## Feature merged but not in force

<a id="shipped-inert"></a>

- **id:** `shipped-inert`
- **severity:** high
- **detection:** judgement
- **linter:** _(none — gap)_
- **consumers:** architecture-design, architectural-review
- **refs:** gate-liveness-corpus

**Anti-pattern.** Code that reads as protection while not being in force — a feature merged behind a flag whose live value is off, a scanner registered but never ticked, or a setting whose only safe value is held in place by a SEPARATE gate rather than by the code that consumes it. The source reads correct, so nobody re-checks whether it runs.

**Preferred.** Read the LIVE value, not the default in the source, and assert reachability — a test or liveness row proving the path executes in production configuration. A feature that cannot be shown to run is not shipped, and a dormant one is put to the owner rather than silently left as it is: skills/rules/references/asking-questions.md § "Nothing Stays Dormant Silently".

## New configurable surface that was not earned

<a id="unearned-configurable-surface"></a>

- **id:** `unearned-configurable-surface`
- **severity:** medium
- **detection:** judgement
- **linter:** _(none — gap)_
- **consumers:** architecture-design, architectural-review
- **refs:** minimal-configurable-surface

**Anti-pattern.** A change that answers "where does this variation live?" by ADDING surface — a new setting, a new flag, a new abstract member — where the value was derivable from something already known, or the specialisation belonged in the single caller that wanted it. The cost is paid at every reader and every implementation rather than once at the definition, so the diff that introduces it looks cheap.

**Preferred.** Derive the value instead of configuring it. Give a setting one reader that resolves it into a value the rest of the code consumes. Put a member only one implementation fills meaningfully into that implementation, not on the base. When an existing surface would have to widen to fit one caller, change the caller.

## Gate performs the guarded side effect before concluding refusal

<a id="gate-side-effect-before-verdict"></a>

- **id:** `gate-side-effect-before-verdict`
- **severity:** high
- **detection:** judgement
- **linter:** _(none — gap)_
- **consumers:** architecture-design, architectural-review
- **refs:** resilience-invariants

**Anti-pattern.** A path that performs an outward write — a push, a PR/issue create, a merge, a colleague post — and only then evaluates a check that returns "refused". The verdict is a lie about the world: retrying is unsafe, the caller cannot reconcile state from the return value, and escalation fires on a non-event. The shape is invisible unless someone happens to retry, and it hides behind an intermediate write whose own hook creates the artifact (a push that fires the pre-push ensure-pr hook opens the PR the later refusal denies opening).

**Preferred.** Every refusal concludes BEFORE the first outward write in the path — group them and return early, rather than interleaving checks with writes. When a check genuinely cannot run until after the fact, it reports "performed, but flagged" and NAMES the artifact that now exists; a refusal that leaves an artifact behind must say so. The regression test asserts the write did not happen, not merely that the verdict was a refusal.

## Destructive op reachable without its guard

<a id="destructive-op-outside-its-guard"></a>

- **id:** `destructive-op-outside-its-guard`
- **severity:** high
- **detection:** judgement
- **linter:** _(none — gap)_
- **consumers:** architecture-design, architectural-review
- **refs:** enforcement-gate-family

**Anti-pattern.** A delete, force-push, reap, drop or overwrite whose safety check sits on ONE caller rather than on the operation itself, so a second call site — a retry, a sibling command, a sub-agent's raw invocation — reaches the destruction with the guard skipped.

**Preferred.** The guard lives at the destructive operation, not at its callers: one chokepoint every path funnels through, refusing on anything it cannot prove disposable. A new call site then inherits the guard instead of re-deriving it.

## Authorization resting on a self-declared identity string

<a id="self-declared-identity-authorization"></a>

- **id:** `self-declared-identity-authorization`
- **severity:** high
- **detection:** judgement
- **linter:** _(none — gap)_
- **consumers:** architecture-design, architectural-review

**Anti-pattern.** An authorization, approval or maker-not-checker decision keyed on an identity the CALLER supplies — an --approver argument, an author field, a role name in a payload — so the actor being gated chooses the value the gate reads.

**Preferred.** Authorize on an identity the caller cannot mint: a credential the forge or the secret store vouches for, or a durable row written by a different actor. Where a caller-supplied id is unavoidable, refuse the ones the acting agent could be (maker ids, loop ids) rather than trusting the string.

## Test function with no assertion

<a id="assert-nothing-test"></a>

- **id:** `assert-nothing-test`
- **severity:** high
- **detection:** judgement
- **linter:** _(none — gap)_
- **consumers:** architecture-design, architectural-review
- **refs:** anti-vacuous-eval

**Anti-pattern.** A def test_... whose body exercises code but asserts nothing (no assert, no self.assert*, no pytest.raises), so it stays green no matter how the behaviour regresses. (Detecting "body lacks an assert" needs an AST walk, not a regex, so this stays a judgement call.)

**Preferred.** Every test names the observable contract and asserts it; if there is nothing to assert, there is no test.

## Test that writes its own baseline / snapshot

<a id="baseline-auto-accept"></a>

- **id:** `baseline-auto-accept`
- **severity:** high
- **detection:** judgement
- **linter:** _(none — gap)_
- **consumers:** architecture-design, architectural-review
- **refs:** anti-vacuous-eval, baseline-auto-accept-redcard

**Anti-pattern.** A test path that re-captures or rewrites its snapshot/baseline as part of the run, so the assertion auto-accepts whatever the buggy screen currently shows. (A regex cannot tell a deliberate, reviewed baseline refresh from a test that silently rewrites its own expectation, so this stays judgement.)

**Preferred.** Baselines are captured deliberately and reviewed; the test asserts against a committed baseline and never rewrites it during a normal run.

## Test mocks the behaviour it is supposed to exercise

<a id="test-mocks-the-unit-under-test"></a>

- **id:** `test-mocks-the-unit-under-test`
- **severity:** high
- **detection:** judgement
- **linter:** _(none — gap)_
- **consumers:** architecture-design, architectural-review
- **refs:** anti-vacuous-eval, test-writing-doctrine

**Anti-pattern.** A test whose subject is replaced by a Mock/patch, asserting on call_args or a MagicMock's return value rather than on real behaviour. It passes against code that never ran, so it survives any regression in the thing it names. Mocking first-party code, Django models, the filesystem under tmp_path, or git itself is this shape. (Distinguishing a legitimate external-boundary mock from one that swallowed the unit under test needs judgement, not a regex.)

**Preferred.** Exercise the real path — Django test client, call_command, a real git repo under tmp_path, an E2E — and mock only unstoppable externals: network, clock, credential stores, third-party subprocesses.

## Guard green only where the defect cannot appear

<a id="vacuous-guard"></a>

- **id:** `vacuous-guard`
- **severity:** high
- **detection:** judgement
- **linter:** _(none — gap)_
- **consumers:** architecture-design, architectural-review, eval
- **refs:** anti-vacuous-eval

**Anti-pattern.** A test or gate that asserts plenty and still guards nothing, because the only path it exercises is the one where the defect cannot occur — a race reproduced under a lock the buggy code never took, a deny-path probe that never reaches the deny, a fixture whose shape forecloses the failure. It is cited as evidence of safety and survives every mutation of the code it names.

**Preferred.** For any guard cited as evidence of safety, NAME THE MUTATION that turns it red, then make it — revert the fix, break the invariant, plant the violation — and observe the red. A guard no mutation can turn red is itself the finding, not proof of the code it wraps.

## Test that claims isolation but reads the venue it runs in

<a id="test-reads-the-ambient-venue"></a>

- **id:** `test-reads-the-ambient-venue`
- **severity:** medium
- **detection:** judgement
- **linter:** _(none — gap)_
- **consumers:** architecture-design, architectural-review
- **refs:** test-writing-doctrine

**Anti-pattern.** A test whose premise is an empty world — no token, no term registry, no control DB — that clears only the inputs its author knew of, so the code under test resolves the missing value from the venue instead: a mounted control DB, an exported token, a git insteadOf rewrite. It is green in CI, where the venue is empty, and red in the worker container every agent runs it in, so each local run pays a control run against main to attribute it.

**Preferred.** Pin every input the path resolves, not only HOME: point each resolver at an absent tmp_path location, as CI's empty venue does, and prove the isolation by running the test inside the worker container.

## Business logic in a view or management command

<a id="logic-in-view-or-command"></a>

- **id:** `logic-in-view-or-command`
- **severity:** medium
- **detection:** judgement
- **linter:** _(none — gap)_
- **consumers:** architecture-design, architectural-review
- **refs:** ac-django-antipatterns-22

**Anti-pattern.** Domain logic living in a view, DRF viewset, or management command instead of on the model/queryset, so the same rule cannot be reused or tested in isolation.

**Preferred.** Fat models, thin views: domain behaviour lives as methods on the model and reusable query logic on a custom QuerySet (see ac-django antipatterns §22).

## FloatField for currency

<a id="float-for-money"></a>

- **id:** `float-for-money`
- **severity:** high
- **detection:** judgement
- **linter:** _(none — gap)_
- **consumers:** architecture-design, architectural-review
- **refs:** ac-django-antipatterns-22

**Anti-pattern.** Storing money in a FloatField, accumulating binary floating-point rounding error on every arithmetic operation. (A regex cannot tell a money field from a legitimate float metric, so this stays a judgement call.)

**Preferred.** Use DecimalField (with explicit max_digits/decimal_places) for monetary values; consider a money type that carries the currency code.

**Accepted waivers.**

- TaskAttempt.cost_usd, EvalScenarioResult.cost_usd/main_cost_usd/aux_cost_usd — provider-cost telemetry, never invoicing; accepted 2026-07 full-tree review. Revisit if these ever feed billing or exact-equality gates.

## GET request with side effects

<a id="get-with-side-effects"></a>

- **id:** `get-with-side-effects`
- **severity:** high
- **detection:** greppable
- **grep hint:** `@require_GET`
- **linter:** _(none — gap)_
- **consumers:** architecture-design, architectural-review, linter
- **refs:** ac-django-antipatterns-22

**Anti-pattern.** A view bound to a safe HTTP GET that mutates state (delete/create/update), so a crawler, prefetch, or refresh silently triggers the mutation.

**Preferred.** Keep GET safe and idempotent; perform mutations under POST/PUT/PATCH/DELETE and enforce with @require_POST / @require_http_methods.

## Signal carrying core domain flow

<a id="signal-for-core-flow"></a>

- **id:** `signal-for-core-flow`
- **severity:** medium
- **detection:** greppable
- **grep hint:** `@receiver\(\s*post_save|@receiver\(\s*pre_save|post_save\.connect\(|pre_save\.connect\(`
- **linter:** _(none — gap)_
- **consumers:** architecture-design, architectural-review, linter
- **refs:** ac-django-antipatterns-22

**Anti-pattern.** A post_save/pre_save receiver implementing core business logic, hiding the flow from the call site and skipping it in data migrations and bulk operations.

**Preferred.** Call domain behaviour explicitly from a model method; reserve signals for integrating third-party app events.

## select_for_update() outside atomic()

<a id="locked-read-the-backend-cannot-honour"></a>

- **id:** `locked-read-the-backend-cannot-honour`
- **severity:** high
- **detection:** judgement
- **linter:** `select-for-update-audit`
- **consumers:** architecture-design, architectural-review, linter

**Anti-pattern.** A select_for_update() that no transaction.atomic() encloses. On PostgreSQL the row locks last only to the end of the enclosing transaction and Django raises outside one, so the call fails on the first request that reaches it.

**Preferred.** Wrap the whole read-modify-write in transaction.atomic(), and gate a claim on select_for_update(skip_locked=True) or a CAS predicate (a filtered UPDATE whose rowcount decides the winner). A helper whose caller owns the transaction declares that contract with a same-line `# select-for-update: caller-atomic` pragma.

## Module past the health threshold

<a id="god-module"></a>

- **id:** `god-module`
- **severity:** medium
- **detection:** judgement
- **linter:** `check_module_health`
- **consumers:** architecture-design, architectural-review, linter
- **refs:** module-health-hook

**Anti-pattern.** A single module accumulating unrelated responsibilities until it exceeds the LOC / module-function / typed-data health thresholds and becomes the place every change has to touch.

**Preferred.** Split by responsibility into cohesive units; prefer methods on classes over module-level functions and typed dataclasses over dict[str, object]. The LOC/function thresholds are mechanized by check_module_health over the diff.

## File placed outside the package whose concern it shares

<a id="file-outside-its-package"></a>

- **id:** `file-outside-its-package`
- **severity:** medium
- **detection:** judgement
- **linter:** _(none — gap)_
- **consumers:** architectural-review, architecture-design
- **refs:** file-hierarchy-check, module-health-hook

**Anti-pattern.** A module sitting beside unrelated neighbours instead of in the package whose concern it shares — a scanner outside the scanners package, a CLI command outside the CLI package, a script or config dropped at the repo root — or a cohesive set of siblings that has grown past the point where it should have become its own subpackage. god-module asks what is INSIDE one file; this asks WHERE the files live. Each placement looked reasonable when it was added, so no single diff reads as wrong and the layout degrades only in aggregate.

**Preferred.** A file lives in the package whose concern it shares, and a cohesive set of siblings serving one concern becomes its own subpackage. Every finding names the concrete target path so the fix needs no re-derivation.

## One concept edited in N files

<a id="concept-with-many-owners"></a>

- **id:** `concept-with-many-owners`
- **severity:** high
- **detection:** judgement
- **linter:** _(none — gap)_
- **consumers:** architecture-design, architectural-review
- **refs:** one-place-test, file-hierarchy-check

**Anti-pattern.** A concept whose next change costs more than one file — most often a module-level helper called from N call sites, which removes the duplicated lines while leaving N places to edit. Two near-misses read as factorization too: exempting a surface over a difference of presentation (a locale string, a date stringified for an encoder, an appended flag) rather than of behaviour or data shape, and deduplicating 3 of 5 sites. god-module asks what is INSIDE one file and file-outside-its-package asks WHERE files live; this asks WHO owns the concept.

**Preferred.** Ask what the next change costs — if this concept changes shape tomorrow, how many files do I touch — and answer ONE. Give the concept an owner the call sites hand the work to, not a function they each re-invoke. Centralising is not flattening: the owner holds the invariant and may keep deliberately distinct strategies distinct, so an owner that erased a deliberate difference is the same finding pointed the other way.

## Second entry point to one concept

<a id="second-entry-point"></a>

- **id:** `second-entry-point`
- **severity:** high
- **detection:** judgement
- **linter:** _(none — gap)_
- **consumers:** architecture-design, architectural-review
- **refs:** rules-6-factorization

**Anti-pattern.** A second public door to a concept that already has one: another CLI verb, MCP tool, management command, function or endpoint that reaches the same behaviour with checks and defaults of its own. A gate, fix or setting applied at one door is missing at the other, and nothing says which door is the real one. concept-with-many-owners counts the files a change edits; this counts the doors a caller can take.

**Preferred.** One entry point per concept, and a new caller goes through it. Where a second door has to exist (a CLI verb over a function, an MCP tool over the same call), it is a thin delegate with no checks or defaults of its own, and a test pins that it calls the entry point.

## Hand-copied constant or list

<a id="hand-copied-list"></a>

- **id:** `hand-copied-list`
- **severity:** high
- **detection:** judgement
- **linter:** _(none — gap)_
- **consumers:** architecture-design, architectural-review
- **refs:** rules-6-factorization

**Anti-pattern.** A constant, list or set of names typed out again instead of imported or derived from its home, for example the same action names in a module, a docstring, a prompt and a test. Each copy is right the day it is written; the next addition lands in one of them and the others silently stop covering it. multi-store-no-arbiter is this shape for persisted runtime state; this entry is its source-code form.

**Preferred.** Import or derive the value from its one home. A copy that has to exist (prose, another language, a generated page) is generated from the home or pinned by a test that goes red when the two differ.

## Lower-level module importing a higher-level one

<a id="backwards-dependency-edge"></a>

- **id:** `backwards-dependency-edge`
- **severity:** high
- **detection:** judgement
- **linter:** `tach`
- **consumers:** architecture-design, architectural-review, linter
- **refs:** module-dependency-graph

**Anti-pattern.** A lower-level module (utils, config, types) importing from a higher-level one (cli, core.management), inverting the dependency DAG and coupling the foundation to its consumers.

**Preferred.** Respect the tach-enforced DAG; break a backwards edge with a callback, registration, or Protocol before implementing the feature. tach decides direction from the declared edges — a regex over imports cannot.

## Overlay re-wraps a platform API instead of using the extension point

<a id="plugin-wraps-platform-api"></a>

- **id:** `plugin-wraps-platform-api`
- **severity:** medium
- **detection:** judgement
- **linter:** _(none — gap)_
- **consumers:** architecture-design, architectural-review
- **refs:** overlay-extension-points

**Anti-pattern.** An overlay reaching past OverlayBase to call platform internals directly, re-implementing behaviour the extension point already provides and drifting from the contract every other overlay honours.

**Preferred.** Implement the OverlayBase hook / Protocol method; let the platform own the behaviour uniformly across overlays.

## List/fetch reads only the first page

<a id="silent-truncation-pagination"></a>

- **id:** `silent-truncation-pagination`
- **severity:** medium
- **detection:** judgement
- **linter:** _(none — gap)_
- **consumers:** architecture-design, architectural-review
- **refs:** silent-truncation-note

**Anti-pattern.** A list or fetch that consumes only page one of a paginated API and treats the partial result as complete, silently dropping everything past the first page.

**Preferred.** Page to exhaustion (or assert the result fits one page); never let a truncated read masquerade as the full set.

## One item's exception aborts the whole sweep

<a id="loop-scanner-no-fault-isolation"></a>

- **id:** `loop-scanner-no-fault-isolation`
- **severity:** high
- **detection:** judgement
- **linter:** _(none — gap)_
- **consumers:** architecture-design, architectural-review
- **refs:** loop-topology, fault-isolation-note

**Anti-pattern.** A loop/scanner sweep where one item raising an exception aborts the entire pass, so a single bad row stops every sibling from being processed.

**Preferred.** Isolate each item — catch and record per-item failure, continue the sweep — so one poison item never starves the rest. A failure of the scan as a whole propagates: the dispatcher already isolates each scanner and records it in the tick report, so catching it into an empty result reads as a quiet tick. A mechanical handler is held to the same rule — _execute_mechanical isolates each one and records its raise, so a handler that catches its own failure into a log line hides a backup or refresh that fails on every tick.

## Long I/O inside the control-plane write transaction

<a id="long-io-holds-control-lock"></a>

- **id:** `long-io-holds-control-lock`
- **severity:** high
- **detection:** judgement
- **linter:** _(none — gap)_
- **consumers:** architecture-design, architectural-review
- **refs:** loop-topology

**Anti-pattern.** A network call, subprocess, agent dispatch or multi-second read performed while a control-plane transaction is open, so its row locks make every other writer of those rows wait behind one slow external dependency and the server ends the idle transaction after its timeout.

**Preferred.** Do the I/O outside the transaction and open the transaction only to persist the result — read, call, then open a short atomic block. A transaction's body contains no call whose duration a remote party decides.

## Unattended scan files its candidates as issues

<a id="unattended-scan-files-candidates"></a>

- **id:** `unattended-scan-files-candidates`
- **severity:** high
- **detection:** judgement
- **linter:** _(none — gap)_
- **consumers:** architecture-design, architectural-review
- **refs:** loop-topology, memory-consolidation

**Anti-pattern.** A loop scanner, cadence task or headless batch pass that turns each candidate it surfaces into a forge issue or ticket directly — a create_issue per candidate, or a dispatched skill told to file them. One unattended pass publishes durable artifacts under the owner's account that nobody decided should exist, and a noisy feed floods the backlog.

**Preferred.** Record each candidate as one PENDING row, idempotent on its source key (PendingArticleSuggestion, PendingTriageRecommendation), surface the news batch as a digest and the triage batch in checking's Triage suggestions group, and file only after explicit approval — no answer files nothing. A shell-denied agent returns its candidates in the result envelope and the server-side recorder writes the rows. The boundary is a single deduped defect report a human must resolve, labelled needs-triage: that is the agent-filed path, not a candidate stream, and the dream binding-reconciliation issue is that case.

## Absent, unreadable or stale signal reported as a definite verdict

<a id="unknown-reported-as-verdict"></a>

- **id:** `unknown-reported-as-verdict`
- **severity:** high
- **detection:** judgement
- **linter:** _(none — gap)_
- **consumers:** architecture-design, architectural-review

**Anti-pattern.** "I cannot see whether X" rendered as "X is false" — a failed read, an empty result, a stale cache or an unreachable dependency collapsed into a confident negative that a caller then consumes as fact. The report is indistinguishable from a genuine measurement, so nobody re-checks it.

**Preferred.** UNKNOWN is a third value and it propagates: a read that failed says so, distinctly from a read that returned nothing, and the consumer decides what to do with the unknown rather than inheriting a fabricated negative.

## Command reports success on a failure it printed

<a id="silent-success-on-failure"></a>

- **id:** `silent-success-on-failure`
- **severity:** high
- **detection:** judgement
- **linter:** _(none — gap)_
- **consumers:** architecture-design, architectural-review
- **refs:** management-command-exit-contract

**Anti-pattern.** A command that writes ERROR to its output and exits 0 — a returned error string, a swallowed exception, a failing step whose status never reaches the exit code. CI, the loop and every unattended caller branch on the code, so the failure is invisible to all of them.

**Preferred.** The exit code carries the verdict the output claims: raise SystemExit(N), or route a structured refusal through the seam that restores the non-zero exit on the argv path. A green exit means the work succeeded.

## Work can stall indefinitely with nothing raising an alarm

<a id="silent-freeze"></a>

- **id:** `silent-freeze`
- **severity:** high
- **detection:** judgement
- **linter:** _(none — gap)_
- **consumers:** architecture-design, architectural-review
- **refs:** resilience-invariants

**Anti-pattern.** A claimed task, lease, queue or wait with no bound and no watchdog, so work an invariant says always progresses can sit forever — and because the absence of movement emits nothing, the freeze is only ever noticed by a human wondering why the board stopped.

**Preferred.** Every claim carries a lease and a heartbeat, and a reaper acts on the expiry; the absence of progress is itself a signal something emits, not a silence someone has to notice.

## Fallback chain that hides the primary failure

<a id="silent-fallback-chain"></a>

- **id:** `silent-fallback-chain`
- **severity:** medium
- **detection:** judgement
- **linter:** _(none — gap)_
- **consumers:** architecture-design, architectural-review
- **refs:** resilience-invariants

**Anti-pattern.** A try/except-or-or chain that silently substitutes a fallback when the primary path fails, so a degraded result looks identical to a healthy one and the failure is never surfaced.

**Preferred.** A fallback is a sanctioned secondary path that records it was taken (log/signal/metric); silent substitution that masks the primary failure is the anti-pattern.

## Same fact in two co-equal stores with no authority

<a id="multi-store-no-arbiter"></a>

- **id:** `multi-store-no-arbiter`
- **severity:** high
- **detection:** judgement
- **linter:** _(none — gap)_
- **consumers:** architecture-design, architectural-review
- **refs:** resilience-invariants, single-source-of-truth-note

**Anti-pattern.** The same fact persisted in two or more co-equal stores with no declared source of truth, so the copies drift and readers disagree with no way to say which is right.

**Preferred.** Name ONE authoritative store; every other copy is a derived cache that refreshes from the authority and is never written independently.

## Multi-line comment block narrating what the code already says

<a id="comment-block-narrates-code"></a>

- **id:** `comment-block-narrates-code`
- **severity:** low
- **detection:** judgement
- **linter:** `check_comment_density`
- **consumers:** architectural-review, architecture-design
- **refs:** comments-as-code

**Anti-pattern.** A comment spanning several lines that restates what the code below it plainly does — a section banner, a step-by-step narration, a docstring echoing the signature. Reviewers skim the wall of prose and stop reading, so the one comment that was genuinely load-bearing is lost among the ones restating the next line.

**Preferred.** One line per comment, carrying only a non-obvious why the code cannot say (a threat model, a protocol quirk, a measured constant). A block longer than one line is a refactor signal — rename or split the code instead of explaining it. Adjacent one-liners are fine when each states a separate point; rationale, tickets and history belong in the commit message.

## Documentation prose that restates the code instead of capturing architecture

<a id="doc-prose-restates-code"></a>

- **id:** `doc-prose-restates-code`
- **severity:** low
- **detection:** judgement
- **linter:** _(none — gap)_
- **consumers:** architectural-review, architecture-design
- **refs:** comments-as-code, keep-blueprint-tight

**Anti-pattern.** A doc or BLUEPRINT section that walks through what a function does line by line, or that describes a mechanism the code has since renamed, moved or removed. It is a second copy of the code's behaviour, so it drifts the moment the code moves, and then confidently asserts the old design to the next reader. Tests do not catch it — 100% coverage says nothing about stale prose.

**Preferred.** Architectural docs answer why the system is shaped this way; what a function does is the code's own job. A section describing a mechanism the change touched is updated or deleted in the same change, and depth past architectural overview moves to a linked appendix.

## Deployment-mode question asked outside its home

<a id="mode-branch-outside-its-home"></a>

- **id:** `mode-branch-outside-its-home`
- **severity:** high
- **detection:** judgement
- **linter:** _(none — gap)_
- **consumers:** architecture-design, architectural-review
- **refs:** deployment-mode-one-home, rules-6-factorization

**Anti-pattern.** Code that asks which deployment mode it runs in (is_company(), is_personal(), deployment_mode.current()) outside src/teatree/deployment_mode.py and the one reader its switch row names, then branches on the answer. Each such branch is a difference between personal and company that no list shows, and a company-only branch is never run by personal use.

**Preferred.** The differences between the modes are the rows of the one home (deployment_mode.SWITCHES, each row naming its one reader); everything else is shared code that reads a switch's value, never the mode. A new difference is a new row. Of every row, company-only ones first, ask whether both modes can share the behaviour so the row can go.

## Credential checked for the kind of account behind it

<a id="account-kind-check-on-a-token"></a>

- **id:** `account-kind-check-on-a-token`
- **severity:** medium
- **detection:** judgement
- **linter:** _(none — gap)_
- **consumers:** architecture-design, architectural-review
- **refs:** deployment-mode-one-home, any-credential-works

**Anti-pattern.** Code that inspects a token to decide whether it belongs to a company or a personal account, then refuses or behaves differently on the answer. The person running the instance may use any credential, which account issued it is their business, and the check is a second, hidden mode switch.

**Preferred.** Accept any credential and let the platform's own answer (a 401, a missing scope) decide. Read a token's kind only where the platform itself issues kinds with different rights, such as Slack's bot and user tokens, and list each such case in src/teatree/deployment_mode.py.

## A shared path that needs one connector

<a id="hard-connector-dependency"></a>

- **id:** `hard-connector-dependency`
- **severity:** high
- **detection:** judgement
- **linter:** _(none — gap)_
- **consumers:** architecture-design, architectural-review
- **refs:** optional-connectors

**Anti-pattern.** Code every loop or every instance runs (start-up, the tick, a shared gate, a dashboard page) that needs a forge, a messenger, the notes service or the model service to be set up or reachable. An instance without that connector, or with it down, then stops work that never touches it.

**Preferred.** Name the connector on the loop whose jobs use it (MiniLoop.uses), so the per-loop check in src/teatree/loops/connector_preflight.py refuses only that loop. A shared path treats a connector that is not set up as absent and carries on.
