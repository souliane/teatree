# Module health — the shrink ratchet, and extract-first

`check_module_health` caps how large a first-party Python module may grow, and holds
every module already over that cap to **shrink-only**. This page is the rule for working
inside one: **extract offsetting code to a sibling BEFORE you add, not after the commit
is refused.**

## What the gate measures

| Check | Cap | Counted as |
|---|---|---|
| Module length | 500 | non-blank, non-comment lines |
| Module-level functions | 10 | Every `def` and `async def` in module scope, including private and conditional definitions. Methods and nested functions are excluded. |
| `dict[str, object]` annotations | 0 | on lines the change ADDED |

Scope is the first-party tree — `src/`, `hooks/` and `scripts/` — minus auto-generated
Django migrations, which legitimately capture a whole app's schema in one file.

Two entry paths share one predicate. The commit stage measures the **index blob** (the
version being committed) against `HEAD`; `--from-ref <base>` measures the **working
tree** across the PR's whole `base..HEAD` range, which is the bypass-proof CI twin.

## Grandfathering: over-cap modules may only shrink

A module already over a cap when the ratchet met it is not forced to split on the next
unrelated PR. It is **grandfathered and ratcheted**: it may hold steady or shrink, never
grow. So a god-module can never re-accrete after a split, and nobody inherits a whole
decomposition mid-task.

The consequence that surprises people: **the two lines a new gate needs are a
violation.**

For example, a module already at 501 counted lines that grows to 503 is refused:

```text
  <module>: 503 LOC, up from 501 (over the 500 cap) — net +2.
  Over-cap files may only shrink — extract first: move at least 2 LOC of an
  in-concern helper out to a sibling module in this same change (docs/module-health.md).
```

There is no bypass. The refusal names the deficit precisely, so the extraction can be
sized before any code is written. The numbers above illustrate the predicate;
`scripts/hooks/check_module_health.py --report-debt` reports current files.

## The rule: extract first

Before adding a line to an over-cap module, move a cohesive helper OUT of it, so the
file nets smaller in the same change.

- **Pick a helper your change already touches.** Deleting unrelated lines to make room
  games the ratchet and churns code you did not come to change. The right extraction is
  one whose concern your ticket is already in.
- **Move the whole concern**, not a fragment — the helper, its private callees, and any
  constant only it reads. Whatever the origin module no longer uses is extra shrink for
  free; `ruff` F401 will name it.
- **Size it against the deficit.** The refusal's `net +N` is the floor, not the target.

## Mechanics that keep a move safe

- **Move every import with the code.** Each importer, each test and each patch names the new module in the same
  change. The old module keeps no line that passes the name on: a reader would find two homes, and a test that
  patches the old one would steer nothing.
- **Import the way down.** The moved code never imports the module it came from. What both need goes to a module of
  its own, imported by both at the top of the file.
- **Patch a name where it is read.** `from a import f` binds `f` in the importer, so a test patches `importer.f`.
- **Alias both module identities** in a `hooks/scripts/` sibling that is also started as a script, so the bare name
  and the `hooks.scripts.<name>` import are ONE module object:

  ```python
  sys.modules.setdefault("<name>", sys.modules[__name__])
  sys.modules.setdefault("hooks.scripts.<name>", sys.modules[__name__])
  ```

## Seeing it coming

Two surfaces report the same predicate before a commit does.

```bash
uv run python scripts/hooks/check_module_health.py --report-debt             # package measurements and grandfathered modules
uv run python scripts/hooks/check_module_health.py --from-ref origin/main    # the CI twin's verdict for this branch
```

The debt report measures lines, Python modules, module-level functions and suppressions per package or tool directory. It includes the Python code that implements the guardrails and reads regular source files outside symlinked paths. Suppression counts use the same lint, type and coverage directives as the PR debt gate. The gate requires contiguous Python source context before attributing an added comment to a directive.

A `PostToolUse` advisory (`hooks/scripts/over_cap_growth_advisory.py`) says the same
thing the moment a write grows an over-cap module, once per session per file. It can
never block — the enforcement stays with the commit ratchet; the advisory only moves the
discovery earlier, so the extraction is planned rather than paid as rework.

The periodic architectural review uses the same counters on the tracked Python files in its checkout. It includes the measured head and package totals in the brief, stores aggregate counts and the capture time for the review task, and records the change since the preceding timestamped capture in its internal completion receipt. A missing, dirty, or unreadable checkout produces an unavailable measurement. Untracked files count as changes unless Git ignores them. The review also reports the live count of deferred imports, the sum of their checked-in pegs, and the number of files over their peg. A missing, unreadable, or invalid peg ledger leaves the structural counts available and marks the deferred-import measurements unavailable.

Tach's file import map supplies the number of cyclic groups among the tracked Python modules. The map can report a cycle inside a boundary that Tach treats as one package. The database-use count covers conventional Django model manager references and cursor calls on Django connections identified by their imports. Both counts describe static source. The review reports when the graph or database-use count could not be measured.

The review records Tach and Import Linter outcomes for the measured checkout. The installed tools inspect a temporary copy of tracked Python source and the boundary configuration. Import Linter evaluates built-in contracts for the TeaTree source package. Results are reported as passed, failed, or unavailable, including when a configuration names a custom contract plugin.
